import hashlib
import hmac
import json
import logging
import time
from decimal import Decimal
from logging.handlers import SMTPHandler
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

import stripe
from django.contrib.auth.models import AnonymousUser, User
from django.db import IntegrityError, connection, transaction
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.models import Customer
from accounts.services import customer_for_user
from catalog.models import Product
from catalog.services import search_products
from ecommerce.log_config import JsonFormatter, ThrottledSMTPHandler
from orders.cart import change_quantity, load_guest_cart, open_cart
from orders.models import Order, OrderItem, ShippingAddress
from orders.services import CheckoutError, StockError, TotalMismatch, start_checkout
from payments.services import complete_payment

SHIPPING = {"address": "1 Road", "city": "Pune", "state": "MH", "zipcode": "411001"}
WEBHOOK_SECRET = "whsec_test"
LOCAL = {"DEBUG": True, "STRIPE_SECRET_KEY": "", "STRIPE_WEBHOOK_SECRET": ""}
STRIPE = {"DEBUG": False, "STRIPE_SECRET_KEY": "sk_test_x", "STRIPE_WEBHOOK_SECRET": WEBHOOK_SECRET}


def make_product(name="Tee", price="10.00", digital=False, stock=10, description=""):
    return Product.objects.create(
        name=name, price=Decimal(price), digital=digital, stock=stock, description=description
    )


def checkout_body(total, *, name="Ada", email="ada@example.com", shipping=None):
    payload = {"form": {"name": name, "email": email, "total": str(total)}}
    if shipping is not None:
        payload["shipping"] = shipping
    return json.dumps(payload)


def signed_header(payload: bytes, secret: str = WEBHOOK_SECRET) -> str:
    """Build a Stripe-Signature header the same way Stripe does."""
    timestamp = int(time.time())
    signature = hmac.new(
        secret.encode(), f"{timestamp}.".encode() + payload, hashlib.sha256
    ).hexdigest()
    return f"t={timestamp},v1={signature}"


def stripe_event(
    event_type, session_id, *, amount_total=1000, payment_status="paid", payment_intent=None
):
    session = {
        "id": session_id,
        "object": "checkout.session",
        "amount_total": amount_total,
        "payment_status": payment_status,
    }
    if payment_intent:
        session["payment_intent"] = payment_intent
    return json.dumps(
        {
            "id": "evt_test",
            "object": "event",
            "type": event_type,
            "data": {"object": session},
        }
    ).encode()


def fake_session(session_id="cs_test_1"):
    return MagicMock(id=session_id, url=f"https://checkout.stripe.test/{session_id}")


class CatalogTests(TestCase):
    def test_store_search_matches_name_and_description(self):
        make_product(name="Blue Mug", description="ceramic")
        make_product(name="Red Hat", description="wool")
        self.assertEqual([p.name for p in search_products("mug")], ["Blue Mug"])
        self.assertEqual([p.name for p in search_products("wool")], ["Red Hat"])

    def test_store_paginates(self):
        for i in range(13):
            make_product(name=f"Item {i:02d}")
        self.assertEqual(len(self.client.get(reverse("store")).context["products"]), 12)
        self.assertEqual(len(self.client.get(reverse("store"), {"page": 2}).context["products"]), 1)

    def test_product_detail_and_404(self):
        product = make_product(description="Soft cotton")
        response = self.client.get(reverse("product", args=[product.pk]))
        self.assertContains(response, "Soft cotton")
        self.assertEqual(self.client.get(reverse("product", args=[999999])).status_code, 404)


class GuestCartTests(TestCase):
    def test_skips_unknown_and_invalid_entries(self):
        product = make_product(price="2.50")
        raw = json.dumps(
            {
                str(product.pk): {"quantity": 3},
                "99999": {"quantity": 1},
                "abc": {"quantity": 1},
                str(product.pk + 1000): "oops",
                str(product.pk) + "0": {"quantity": -4},
            }
        )
        cart = load_guest_cart(raw)
        self.assertEqual(cart.get_cart_total, Decimal("7.50"))
        self.assertEqual(cart.get_cart_items, 3)

    def test_malformed_cookie_is_an_empty_cart(self):
        self.assertEqual(load_guest_cart("not-json").lines, [])
        self.assertEqual(load_guest_cart("[1, 2]").lines, [])

    def test_store_loads_with_malformed_cart_cookie(self):
        client = Client()
        client.cookies["cart"] = "not-json"
        self.assertEqual(client.get(reverse("store")).status_code, 200)


class CartPageTests(TestCase):
    def test_logged_in_user_without_customer_can_open_cart(self):
        user = User.objects.create_user("ada", password="x")
        self.client.force_login(user)
        self.assertEqual(self.client.get(reverse("cart")).status_code, 200)
        self.assertTrue(Customer.objects.filter(user=user).exists())

    def test_cart_page_query_count_does_not_grow_with_items(self):
        user = User.objects.create_user("ada", password="x")
        self.client.force_login(user)
        products = [make_product(name=f"p{i}") for i in range(5)]
        cart = open_cart(customer_for_user(user))

        def count_queries():
            with CaptureQueriesContext(connection) as ctx:
                self.client.get(reverse("checkout"))
            return len(ctx.captured_queries)

        OrderItem.objects.create(order=cart, product=products[0], quantity=1)
        queries_with_one = count_queries()
        for product in products[1:]:
            OrderItem.objects.create(order=cart, product=product, quantity=2)
        self.assertEqual(queries_with_one, count_queries())


class UpdateItemTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("ada", password="x")
        self.product = make_product(stock=2)
        self.url = reverse("update_item")

    def post(self, action, product_id=None):
        body = json.dumps({"product_id": product_id or self.product.pk, "action": action})
        return self.client.post(self.url, body, content_type="application/json")

    def test_anonymous_user_gets_401(self):
        response = Client().post(
            self.url,
            json.dumps({"product_id": self.product.pk, "action": "add"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 401)

    def test_get_is_not_allowed(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(self.url).status_code, 405)

    def test_add_then_remove_to_zero_deletes_item(self):
        self.client.force_login(self.user)
        self.post("add")
        self.post("add")
        self.assertEqual(OrderItem.objects.get().quantity, 2)
        self.post("remove")
        self.post("remove")
        self.post("remove")
        self.assertFalse(OrderItem.objects.exists())

    def test_cannot_add_more_than_stock(self):
        self.client.force_login(self.user)
        self.post("add")
        self.post("add")
        response = self.post("add")
        self.assertEqual(response.status_code, 400)
        self.assertIn("Only 2", response.json()["error"])
        self.assertEqual(OrderItem.objects.get().quantity, 2)

    def test_unknown_product_returns_404(self):
        self.client.force_login(self.user)
        self.assertEqual(self.post("add", product_id=999999).status_code, 404)

    def test_unknown_action_returns_400(self):
        self.client.force_login(self.user)
        self.assertEqual(self.post("delete").status_code, 400)


class LoginAndRegisterTests(TestCase):
    def test_guest_cart_is_merged_on_login(self):
        product = make_product(stock=5)
        User.objects.create_user("ada", password="pw-123456!")
        self.client.cookies["cart"] = json.dumps({str(product.pk): {"quantity": 2}})

        response = self.client.post(reverse("login"), {"username": "ada", "password": "pw-123456!"})

        self.assertEqual(response.status_code, 302)
        cart = Order.objects.get(status=Order.Status.OPEN)
        self.assertEqual(cart.orderitem_set.get().quantity, 2)
        self.assertEqual(response.cookies["cart"].value, "")

    def test_merge_respects_stock(self):
        product = make_product(stock=3)
        user = User.objects.create_user("ada", password="pw-123456!")
        cart = open_cart(customer_for_user(user))
        OrderItem.objects.create(order=cart, product=product, quantity=2)
        self.client.cookies["cart"] = json.dumps({str(product.pk): {"quantity": 5}})

        self.client.post(reverse("login"), {"username": "ada", "password": "pw-123456!"})

        self.assertEqual(OrderItem.objects.get(order=cart).quantity, 3)

    def test_register_creates_account_and_logs_in(self):
        response = self.client.post(
            reverse("register"),
            {
                "username": "grace",
                "email": "grace@example.com",
                "password1": "Sup3r-secret-pw",
                "password2": "Sup3r-secret-pw",
            },
        )
        self.assertRedirects(response, reverse("store"))
        self.assertEqual(User.objects.get(username="grace").email, "grace@example.com")
        self.assertEqual(self.client.get(reverse("order_list")).status_code, 200)

    def test_register_rejects_duplicate_email(self):
        User.objects.create_user("ada", email="ada@example.com", password="x")
        response = self.client.post(
            reverse("register"),
            {
                "username": "ada2",
                "email": "ADA@example.com",
                "password1": "Sup3r-secret-pw",
                "password2": "Sup3r-secret-pw",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(User.objects.filter(username="ada2").exists())


@override_settings(**LOCAL)
class LocalCheckoutTests(TestCase):
    """Checkout with the dev stand-in gateway (no Stripe key, DEBUG on)."""

    def setUp(self):
        self.product = make_product(price="10.00", stock=5)
        self.client.cookies["cart"] = json.dumps({str(self.product.pk): {"quantity": 3}})

    def post(self, body):
        return self.client.post(reverse("process_order"), body, content_type="application/json")

    def test_guest_checkout_pays_and_takes_stock(self):
        response = self.post(checkout_body("30.00", shipping=SHIPPING))

        self.assertEqual(response.status_code, 200)
        self.assertIn("/checkout/success/?session_id=local_", response.json()["redirect"])
        order = Order.objects.get()
        self.assertEqual(order.status, Order.Status.PAID)
        self.assertTrue(ShippingAddress.objects.filter(order=order, city="Pune").exists())
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 2)

    def test_tampered_total_is_rejected_and_nothing_is_written(self):
        response = self.post(checkout_body("0.01", shipping=SHIPPING))
        self.assertEqual(response.status_code, 409)
        self.assertFalse(Order.objects.exists())
        self.assertFalse(Customer.objects.exists())

    def test_insufficient_stock_is_rejected(self):
        self.product.stock = 1
        self.product.save()
        response = self.post(checkout_body("30.00", shipping=SHIPPING))
        self.assertEqual(response.status_code, 400)
        self.assertIn("Only 1", response.json()["error"])
        self.assertFalse(Order.objects.exists())

    def test_missing_form_field_returns_400(self):
        response = self.post(json.dumps({"form": {"name": "Ada"}, "shipping": SHIPPING}))
        self.assertEqual(response.status_code, 400)

    def test_non_object_body_returns_400(self):
        self.assertEqual(self.post("[1, 2]").status_code, 400)

    def test_invalid_email_returns_400(self):
        response = self.post(checkout_body("30.00", email="not-an-email", shipping=SHIPPING))
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Order.objects.exists())

    def test_incomplete_shipping_returns_400(self):
        response = self.post(checkout_body("30.00", shipping=dict(SHIPPING, city="")))
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Order.objects.exists())

    def test_digital_only_cart_needs_no_shipping(self):
        self.product.digital = True
        self.product.save()
        self.assertEqual(self.post(checkout_body("30.00")).status_code, 200)
        self.assertFalse(ShippingAddress.objects.exists())

    def test_empty_cart_cannot_be_checked_out(self):
        self.client.cookies["cart"] = "{}"
        self.assertEqual(self.post(checkout_body("0.00")).status_code, 400)
        self.assertFalse(Order.objects.exists())

    def test_get_is_not_allowed(self):
        self.assertEqual(self.client.get(reverse("process_order")).status_code, 405)

    def test_logged_in_checkout_pays_open_cart(self):
        user = User.objects.create_user("ada", password="x", email="ada@example.com")
        self.client.force_login(user)
        self.client.cookies.pop("cart", None)
        cart = open_cart(customer_for_user(user))
        OrderItem.objects.create(order=cart, product=self.product, quantity=2)

        response = self.post(checkout_body("20.00", shipping=SHIPPING))

        self.assertEqual(response.status_code, 200)
        cart.refresh_from_db()
        self.assertEqual(cart.status, Order.Status.PAID)
        self.assertFalse(Order.objects.filter(customer=cart.customer, status="open").exists())

    def test_logged_in_tampered_total_is_rejected(self):
        user = User.objects.create_user("ada", password="x", email="ada@example.com")
        self.client.force_login(user)
        cart = open_cart(customer_for_user(user))
        OrderItem.objects.create(order=cart, product=self.product, quantity=2)

        self.assertEqual(self.post(checkout_body("1.00", shipping=SHIPPING)).status_code, 409)
        cart.refresh_from_db()
        self.assertEqual(cart.status, Order.Status.OPEN)


@override_settings(**STRIPE)
class StripeCheckoutTests(TestCase):
    def setUp(self):
        self.product = make_product(price="10.00", stock=5)
        self.client.cookies["cart"] = json.dumps({str(self.product.pk): {"quantity": 2}})

    def post_checkout(self):
        return self.client.post(
            reverse("process_order"),
            checkout_body("20.00", shipping=SHIPPING),
            content_type="application/json",
        )

    @patch("payments.gateways.stripe.checkout.Session.create")
    def test_checkout_creates_stripe_session_and_waits_for_payment(self, create):
        create.return_value = fake_session("cs_test_1")

        response = self.post_checkout()

        self.assertEqual(response.json(), {"redirect": "https://checkout.stripe.test/cs_test_1"})
        order = Order.objects.get()
        self.assertEqual(order.status, Order.Status.PENDING)
        self.assertEqual(order.payment_session_id, "cs_test_1")
        kwargs = create.call_args.kwargs
        self.assertEqual(kwargs["api_key"], "sk_test_x")
        self.assertEqual(kwargs["mode"], "payment")
        self.assertEqual(kwargs["line_items"][0]["price_data"]["unit_amount"], 1000)
        self.assertTrue(kwargs["success_url"].endswith("?session_id={CHECKOUT_SESSION_ID}"))
        self.assertEqual(kwargs["metadata"], {"order_id": str(order.pk)})
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 5)  # stock is only taken once paid

    @patch("payments.gateways.stripe.checkout.Session.create")
    def test_provider_failure_returns_503_and_cancels_order(self, create):
        create.side_effect = stripe.StripeError("network down")

        response = self.post_checkout()

        self.assertEqual(response.status_code, 503)
        self.assertEqual(Order.objects.get().status, Order.Status.CANCELLED)

    @patch("payments.gateways.stripe.checkout.Session.create")
    def test_provider_failure_for_user_restores_their_cart(self, create):
        create.side_effect = stripe.StripeError("network down")
        user = User.objects.create_user("ada", password="x", email="ada@example.com")
        self.client.force_login(user)
        self.client.cookies.pop("cart", None)
        cart = open_cart(customer_for_user(user))
        OrderItem.objects.create(order=cart, product=self.product, quantity=2)

        self.assertEqual(self.post_checkout().status_code, 503)

        # The failed checkout row is cancelled; its items are back in a fresh open cart.
        cart.refresh_from_db()
        self.assertEqual(cart.status, Order.Status.CANCELLED)
        self.assertEqual(open_cart(customer_for_user(user)).orderitem_set.get().quantity, 2)

    def test_webhook_rejects_bad_signature(self):
        payload = stripe_event("checkout.session.completed", "cs_test_1")
        response = self.client.post(
            reverse("stripe_webhook"),
            payload,
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE=signed_header(payload, secret="wrong"),
        )
        self.assertEqual(response.status_code, 400)

    def test_webhook_rejects_missing_signature(self):
        payload = stripe_event("checkout.session.completed", "cs_test_1")
        response = self.client.post(
            reverse("stripe_webhook"), payload, content_type="application/json"
        )
        self.assertEqual(response.status_code, 400)

    @patch("payments.gateways.stripe.checkout.Session.create")
    def test_paid_webhook_completes_order_once(self, create):
        create.return_value = fake_session("cs_test_1")
        self.post_checkout()
        payload = stripe_event("checkout.session.completed", "cs_test_1", amount_total=2000)
        url = reverse("stripe_webhook")
        headers = {"HTTP_STRIPE_SIGNATURE": signed_header(payload)}

        first = self.client.post(url, payload, content_type="application/json", **headers)
        # Stripe retries webhooks, so a repeat must not take stock twice.
        self.client.post(url, payload, content_type="application/json", **headers)

        self.assertEqual(first.status_code, 200)
        self.assertEqual(Order.objects.get().status, Order.Status.PAID)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 3)

    @patch("payments.gateways.stripe.checkout.Session.create")
    def test_unpaid_webhook_does_not_complete_order(self, create):
        create.return_value = fake_session("cs_test_1")
        self.post_checkout()
        payload = stripe_event(
            "checkout.session.completed", "cs_test_1", amount_total=2000, payment_status="unpaid"
        )
        self.client.post(
            reverse("stripe_webhook"),
            payload,
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE=signed_header(payload),
        )
        self.assertEqual(Order.objects.get().status, Order.Status.PENDING)

    @patch("payments.gateways.stripe.Refund.create")
    @patch("payments.gateways.stripe.checkout.Session.create")
    def test_amount_mismatch_cancels_order(self, create, refund_create):
        create.return_value = fake_session("cs_test_1")
        refund_create.return_value = MagicMock(id="re_1", status="succeeded")
        self.post_checkout()
        payload = stripe_event(
            "checkout.session.completed", "cs_test_1", amount_total=1, payment_intent="pi_1"
        )
        with self.assertLogs("orders.services", level="ERROR"):
            self.client.post(
                reverse("stripe_webhook"),
                payload,
                content_type="application/json",
                HTTP_STRIPE_SIGNATURE=signed_header(payload),
            )
        self.assertEqual(Order.objects.get().status, Order.Status.CANCELLED)

    @patch("payments.gateways.stripe.checkout.Session.create")
    def test_expired_session_restores_user_cart(self, create):
        create.return_value = fake_session("cs_test_1")
        user = User.objects.create_user("ada", password="x", email="ada@example.com")
        self.client.force_login(user)
        self.client.cookies.pop("cart", None)
        cart = open_cart(customer_for_user(user))
        OrderItem.objects.create(order=cart, product=self.product, quantity=2)
        self.post_checkout()

        payload = stripe_event("checkout.session.expired", "cs_test_1")
        self.client.post(
            reverse("stripe_webhook"),
            payload,
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE=signed_header(payload),
        )

        cart.refresh_from_db()
        self.assertEqual(cart.status, Order.Status.CANCELLED)
        self.assertEqual(open_cart(customer_for_user(user)).orderitem_set.get().quantity, 2)

    @patch("payments.gateways.stripe.checkout.Session.create")
    def test_cancel_link_restores_cart_with_valid_token(self, create):
        create.return_value = fake_session("cs_test_1")
        user = User.objects.create_user("ada", password="x", email="ada@example.com")
        self.client.force_login(user)
        self.client.cookies.pop("cart", None)
        cart = open_cart(customer_for_user(user))
        OrderItem.objects.create(order=cart, product=self.product, quantity=2)
        self.post_checkout()
        token = parse_qs(urlparse(create.call_args.kwargs["cancel_url"]).query)["token"][0]

        response = self.client.get(reverse("checkout_cancel"), {"token": token})

        self.assertRedirects(response, reverse("cart"))
        self.assertEqual(open_cart(customer_for_user(user)).orderitem_set.get().quantity, 2)

    def test_cancel_link_rejects_forged_token(self):
        response = self.client.get(reverse("checkout_cancel"), {"token": "forged"})
        self.assertEqual(response.status_code, 404)

    def test_success_page_clears_guest_cookie(self):
        Order.objects.create(status=Order.Status.PAID, payment_session_id="cs_ok")
        response = self.client.get(reverse("checkout_success"), {"session_id": "cs_ok"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.cookies["cart"].value, "")

    def test_success_page_unknown_session_is_404(self):
        self.assertEqual(
            self.client.get(reverse("checkout_success"), {"session_id": "nope"}).status_code, 404
        )


class PaymentServiceTests(TestCase):
    def test_paid_order_whose_stock_disappeared_is_cancelled_and_logged(self):
        product = make_product(stock=2)
        order = start_checkout(
            user=AnonymousUser(),
            guest_cart_raw=json.dumps({str(product.pk): {"quantity": 2}}),
            total=Decimal("20.00"),
            name="Ada",
            email="ada@example.com",
            shipping=SHIPPING,
        )
        order.payment_session_id = "cs_short"
        order.save()
        Product.objects.filter(pk=product.pk).update(stock=0)

        with self.assertLogs("orders.services", level="ERROR"):
            complete_payment("cs_short", 2000)

        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.CANCELLED)
        product.refresh_from_db()
        self.assertEqual(product.stock, 0)

    def test_guest_orders_never_share_a_customer(self):
        product = make_product()
        raw = json.dumps({str(product.pk): {"quantity": 1}})
        kwargs = dict(total=Decimal("10.00"), shipping=SHIPPING, guest_cart_raw=raw)
        start_checkout(user=AnonymousUser(), name="Attacker", email="shared@example.com", **kwargs)
        start_checkout(user=AnonymousUser(), name="Victim", email="shared@example.com", **kwargs)
        names = sorted(
            Customer.objects.filter(email="shared@example.com").values_list("name", flat=True)
        )
        self.assertEqual(names, ["Attacker", "Victim"])

    def test_total_mismatch_raises_before_writing(self):
        product = make_product()
        raw = json.dumps({str(product.pk): {"quantity": 1}})
        with self.assertRaises(TotalMismatch):
            start_checkout(
                user=AnonymousUser(),
                total=Decimal("9.99"),
                name="A",
                email="a@b.co",
                guest_cart_raw=raw,
                shipping=SHIPPING,
            )
        self.assertFalse(Order.objects.exists())

    def test_missing_guest_name_raises(self):
        product = make_product()
        raw = json.dumps({str(product.pk): {"quantity": 1}})
        with self.assertRaises(CheckoutError):
            start_checkout(
                user=AnonymousUser(),
                total=Decimal("10.00"),
                name="",
                email="a@b.co",
                guest_cart_raw=raw,
                shipping=SHIPPING,
            )

    def test_change_quantity_refuses_past_stock(self):
        product = make_product(stock=1)
        user = User.objects.create_user("ada", password="x")
        change_quantity(user, product, "add")
        with self.assertRaises(StockError):
            change_quantity(user, product, "add")


class OrderHistoryTests(TestCase):
    def setUp(self):
        self.ada = User.objects.create_user("ada", password="x")
        self.grace = User.objects.create_user("grace", password="x")
        self.ada_order = Order.objects.create(
            customer=customer_for_user(self.ada), status=Order.Status.PAID
        )
        self.grace_order = Order.objects.create(
            customer=customer_for_user(self.grace), status=Order.Status.PAID
        )

    def test_order_list_requires_login(self):
        self.assertEqual(self.client.get(reverse("order_list")).status_code, 302)

    def test_order_list_shows_only_own_completed_orders(self):
        self.client.force_login(self.ada)
        response = self.client.get(reverse("order_list"))
        self.assertEqual(list(response.context["orders"]), [self.ada_order])

    def test_cannot_open_someone_elses_order(self):
        self.client.force_login(self.ada)
        other = reverse("order_detail", args=[self.grace_order.pk])
        self.assertEqual(self.client.get(other).status_code, 404)
        own = reverse("order_detail", args=[self.ada_order.pk])
        self.assertEqual(self.client.get(own).status_code, 200)


class ConstraintTests(TestCase):
    def test_customer_can_have_only_one_open_cart(self):
        customer = Customer.objects.create(email="a@b.co")
        Order.objects.create(customer=customer)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Order.objects.create(customer=customer)

    def test_paid_orders_are_not_limited(self):
        customer = Customer.objects.create(email="a@b.co")
        Order.objects.create(customer=customer, status=Order.Status.PAID)
        Order.objects.create(customer=customer, status=Order.Status.PAID)
        self.assertEqual(Order.objects.filter(customer=customer).count(), 2)

    def test_product_appears_once_per_order(self):
        product = make_product()
        order = Order.objects.create()
        OrderItem.objects.create(order=order, product=product, quantity=1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            OrderItem.objects.create(order=order, product=product, quantity=1)


class MoneyTests(TestCase):
    def test_decimal_totals_are_exact(self):
        product = make_product(price="0.10")
        order = Order.objects.create(customer=Customer.objects.create(email="a@b.co"))
        OrderItem.objects.create(order=order, product=product, quantity=3)
        self.assertEqual(order.get_cart_total, Decimal("0.30"))


class AsyncLoggingTests(TestCase):
    def test_json_formatter_includes_request_id(self):
        record = logging.LogRecord("core", logging.ERROR, __file__, 1, "boom", None, None)
        record.request_id = "abc123"
        payload = json.loads(JsonFormatter().format(record))
        self.assertEqual(payload["message"], "boom")
        self.assertEqual(payload["request_id"], "abc123")

    def test_critical_mail_is_throttled_per_message(self):
        handler = ThrottledSMTPHandler(
            mailhost=("localhost", 25),
            fromaddr="a@b.co",
            toaddrs=["c@d.co"],
            subject="test",
            window=300,
        )
        record = logging.LogRecord(
            "core",
            logging.CRITICAL,
            __file__,
            1,
            "payment down",
            None,
            None,
        )
        with patch.object(SMTPHandler, "emit") as base_emit:
            handler.emit(record)
            handler.emit(record)
            handler.emit(logging.LogRecord("core", 50, __file__, 1, "other", None, None))
        self.assertEqual(base_emit.call_count, 2)
