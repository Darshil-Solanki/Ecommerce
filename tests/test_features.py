"""Tests for coupons, reviews, the sales dashboard, demo data and Sentry."""

import hashlib
import hmac
import json
import os
import subprocess
import sys
import time
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.contrib.auth.models import AnonymousUser, User
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.services import customer_for_user
from catalog.models import Product, Review
from catalog.services import ReviewError, can_review, submit_review
from dashboard.charts import bar_chart, nice_ceiling
from dashboard.summary import DayPoint, sales_summary
from orders.models import Coupon, Order, OrderItem
from orders.services import CouponError, quote_coupon, start_checkout
from payments.services import complete_payment

SHIPPING = {"address": "1 Road", "city": "Pune", "state": "MH", "zipcode": "411001"}
WEBHOOK_SECRET = "whsec_test"
LOCAL = {"DEBUG": True, "STRIPE_SECRET_KEY": "", "STRIPE_WEBHOOK_SECRET": ""}
STRIPE = {"DEBUG": False, "STRIPE_SECRET_KEY": "sk_test_x", "STRIPE_WEBHOOK_SECRET": WEBHOOK_SECRET}


def make_product(name="Tee", price="50.00", stock=10):
    return Product.objects.create(name=name, price=Decimal(price), stock=stock)


def make_coupon(code="SAVE10", kind=Coupon.Kind.PERCENT, value="10", **extra):
    return Coupon.objects.create(code=code, kind=kind, value=Decimal(value), **extra)


def paid_order(user, product, quantity=1, when=None, discount="0.00"):
    order = Order.objects.create(
        customer=customer_for_user(user),
        status=Order.Status.PAID,
        paid_at=when or timezone.now(),
        discount=Decimal(discount),
    )
    OrderItem.objects.create(order=order, product=product, quantity=quantity)
    return order


def checkout_body(total, *, coupon="", shipping=SHIPPING):
    return json.dumps(
        {
            "form": {
                "name": "Ada",
                "email": "ada@example.com",
                "total": str(total),
                "coupon": coupon,
            },
            "shipping": shipping,
        }
    )


def signed_header(payload: bytes) -> str:
    timestamp = int(time.time())
    signature = hmac.new(
        WEBHOOK_SECRET.encode(), f"{timestamp}.".encode() + payload, hashlib.sha256
    ).hexdigest()
    return f"t={timestamp},v1={signature}"


class QuoteCouponTests(TestCase):
    def test_percent_discount_is_rounded_to_cents(self):
        make_coupon(value="10")
        _, discount = quote_coupon("SAVE10", Decimal("33.33"))
        self.assertEqual(discount, Decimal("3.33"))

    def test_fixed_discount(self):
        make_coupon("FIVE", Coupon.Kind.FIXED, "5")
        _, discount = quote_coupon("FIVE", Decimal("20.00"))
        self.assertEqual(discount, Decimal("5.00"))

    def test_fixed_discount_never_exceeds_the_subtotal(self):
        coupon = make_coupon("BIG", Coupon.Kind.FIXED, "500")
        self.assertEqual(coupon.discount_for(Decimal("20.00")), Decimal("20.00"))

    def test_code_is_case_and_space_insensitive(self):
        make_coupon("SAVE10")
        coupon, _ = quote_coupon("  save10 ", Decimal("100.00"))
        self.assertEqual(coupon.code, "SAVE10")

    def test_unknown_and_inactive_codes_look_the_same(self):
        make_coupon("OFF", active=False)
        for code in ("NOPE", "OFF"):
            with self.assertRaisesMessage(CouponError, "not valid"):
                quote_coupon(code, Decimal("100.00"))

    def test_validity_window(self):
        now = timezone.now()
        make_coupon("FUTURE", valid_from=now + timedelta(days=1))
        make_coupon("PAST", valid_until=now - timedelta(days=1))
        with self.assertRaisesMessage(CouponError, "not active yet"):
            quote_coupon("FUTURE", Decimal("100.00"))
        with self.assertRaisesMessage(CouponError, "expired"):
            quote_coupon("PAST", Decimal("100.00"))

    def test_minimum_order(self):
        make_coupon("BIGSPEND", min_order=Decimal("100"))
        with self.assertRaisesMessage(CouponError, "at least $100"):
            quote_coupon("BIGSPEND", Decimal("99.99"))

    def test_usage_limit(self):
        make_coupon("ONCE", max_uses=1)
        Coupon.objects.filter(code="ONCE").update(used_count=1)
        with self.assertRaisesMessage(CouponError, "fully redeemed"):
            quote_coupon("ONCE", Decimal("100.00"))

    def test_coupon_cannot_push_the_total_below_the_minimum(self):
        make_coupon("ALMOSTFREE", Coupon.Kind.FIXED, "10")
        with self.assertRaisesMessage(CouponError, "below"):
            quote_coupon("ALMOSTFREE", Decimal("10.20"))


class CouponConstraintTests(TestCase):
    def test_percent_over_100_is_rejected(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_coupon("TOOMUCH", value="150")

    def test_zero_value_is_rejected(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_coupon("ZERO", value="0")

    def test_negative_order_discount_is_rejected(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Order.objects.create(discount=Decimal("-1.00"))


class CouponQuoteEndpointTests(TestCase):
    def setUp(self):
        self.product = make_product(price="50.00")
        make_coupon("SAVE10")
        self.client.cookies["cart"] = json.dumps({str(self.product.pk): {"quantity": 2}})

    def post(self, body):
        return self.client.post(
            reverse("coupon_quote"), json.dumps(body), content_type="application/json"
        )

    def test_returns_discount_and_new_total(self):
        data = self.post({"code": "save10"}).json()
        self.assertEqual(data, {"code": "SAVE10", "discount": "10.00", "total": "90.00"})

    def test_invalid_code_is_400(self):
        response = self.post({"code": "NOPE"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("not valid", response.json()["error"])

    def test_empty_code_is_400(self):
        self.assertEqual(self.post({"code": "  "}).status_code, 400)

    def test_get_is_not_allowed(self):
        self.assertEqual(self.client.get(reverse("coupon_quote")).status_code, 405)


@override_settings(**LOCAL)
class CouponCheckoutTests(TestCase):
    def setUp(self):
        self.product = make_product(price="50.00", stock=5)
        self.coupon = make_coupon("SAVE10", max_uses=1)
        self.client.cookies["cart"] = json.dumps({str(self.product.pk): {"quantity": 2}})

    def post(self, body):
        return self.client.post(reverse("process_order"), body, content_type="application/json")

    def test_discounted_checkout_saves_the_discount_and_counts_the_use(self):
        response = self.post(checkout_body("90.00", coupon="SAVE10"))

        self.assertEqual(response.status_code, 200)
        order = Order.objects.get()
        self.assertEqual(order.status, Order.Status.PAID)
        self.assertEqual((order.coupon, order.discount), (self.coupon, Decimal("10.00")))
        self.assertEqual(order.payable_total, Decimal("90.00"))
        self.assertIsNotNone(order.paid_at)
        self.coupon.refresh_from_db()
        self.assertEqual(self.coupon.used_count, 1)

    def test_full_price_with_a_coupon_is_a_stale_page(self):
        self.assertEqual(self.post(checkout_body("100.00", coupon="SAVE10")).status_code, 409)
        self.assertFalse(Order.objects.exists())

    def test_discounted_price_without_the_coupon_is_rejected(self):
        self.assertEqual(self.post(checkout_body("90.00")).status_code, 409)
        self.assertFalse(Order.objects.exists())

    def test_invalid_coupon_at_checkout_is_400_and_writes_nothing(self):
        response = self.post(checkout_body("100.00", coupon="NOPE"))
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Order.objects.exists())

    def test_single_use_coupon_cannot_be_used_twice(self):
        self.assertEqual(self.post(checkout_body("90.00", coupon="SAVE10")).status_code, 200)
        self.client.cookies["cart"] = json.dumps({str(self.product.pk): {"quantity": 2}})
        self.assertEqual(self.post(checkout_body("90.00", coupon="SAVE10")).status_code, 400)

    def test_concurrent_overrun_is_honoured_and_logged(self):
        # Two customers were each quoted the last use. Both are pending; the second to pay
        # still gets the discount they were promised, and the overrun is logged.
        raw = json.dumps({str(self.product.pk): {"quantity": 2}})
        first = start_checkout(
            user=AnonymousUser(),
            guest_cart_raw=raw,
            total=Decimal("90.00"),
            name="Ada",
            email="ada@example.com",
            shipping=SHIPPING,
            coupon_code="SAVE10",
        )
        first.payment_session_id = "cs_first"
        first.save()
        second = Order.objects.create(
            customer=first.customer,
            status=Order.Status.PENDING,
            coupon=self.coupon,
            discount=Decimal("10.00"),
            payment_session_id="cs_second",
        )
        OrderItem.objects.create(order=second, product=self.product, quantity=2)

        complete_payment("cs_first", 9000)
        with self.assertLogs("orders.services", level="WARNING"):
            complete_payment("cs_second", 9000)

        self.coupon.refresh_from_db()
        self.assertEqual(self.coupon.used_count, 2)


@override_settings(**STRIPE)
class StripeCouponTests(TestCase):
    def setUp(self):
        self.product = make_product(price="50.00", stock=5)
        make_coupon("SAVE10")
        self.client.cookies["cart"] = json.dumps({str(self.product.pk): {"quantity": 2}})

    @patch("payments.gateways.stripe.Coupon.create")
    @patch("payments.gateways.stripe.checkout.Session.create")
    def test_discount_is_sent_to_stripe_as_a_one_use_coupon(self, create_session, create_coupon):
        create_coupon.return_value = MagicMock(id="co_1")
        create_session.return_value = MagicMock(id="cs_1", url="https://checkout.stripe.test/cs_1")

        response = self.client.post(
            reverse("process_order"),
            checkout_body("90.00", coupon="SAVE10"),
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        coupon_kwargs = create_coupon.call_args.kwargs
        self.assertEqual(coupon_kwargs["amount_off"], 1000)
        self.assertEqual(coupon_kwargs["max_redemptions"], 1)
        self.assertEqual(create_session.call_args.kwargs["discounts"], [{"coupon": "co_1"}])

    @patch("payments.gateways.stripe.checkout.Session.create")
    def test_no_stripe_coupon_without_a_discount(self, create_session):
        create_session.return_value = MagicMock(id="cs_1", url="https://checkout.stripe.test/cs_1")
        self.client.post(
            reverse("process_order"), checkout_body("100.00"), content_type="application/json"
        )
        self.assertIsNone(create_session.call_args.kwargs["discounts"])

    @patch("payments.gateways.stripe.Coupon.create")
    @patch("payments.gateways.stripe.checkout.Session.create")
    def test_webhook_amount_must_match_the_discounted_total(self, create_session, create_coupon):
        create_coupon.return_value = MagicMock(id="co_1")
        create_session.return_value = MagicMock(id="cs_1", url="https://checkout.stripe.test/cs_1")
        self.client.post(
            reverse("process_order"),
            checkout_body("90.00", coupon="SAVE10"),
            content_type="application/json",
        )

        def webhook(amount):
            payload = json.dumps(
                {
                    "id": "evt_1",
                    "object": "event",
                    "type": "checkout.session.completed",
                    "data": {
                        "object": {
                            "id": "cs_1",
                            "object": "checkout.session",
                            "amount_total": amount,
                            "payment_status": "paid",
                        }
                    },
                }
            ).encode()
            return self.client.post(
                reverse("stripe_webhook"),
                payload,
                content_type="application/json",
                HTTP_STRIPE_SIGNATURE=signed_header(payload),
            )

        with self.assertLogs("orders.services", level="ERROR"):
            webhook(10000)  # the full price: the discount was not applied by Stripe
        self.assertEqual(Order.objects.get().status, Order.Status.CANCELLED)


class ReviewServiceTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("ada", password="x")
        self.product = make_product()

    def test_only_buyers_with_a_paid_order_can_review(self):
        self.assertFalse(can_review(self.user, self.product))
        self.assertFalse(can_review(AnonymousUser(), self.product))

        pending = Order.objects.create(
            customer=customer_for_user(self.user), status=Order.Status.PENDING
        )
        OrderItem.objects.create(order=pending, product=self.product, quantity=1)
        self.assertFalse(can_review(self.user, self.product))

        paid_order(self.user, self.product)
        self.assertTrue(can_review(self.user, self.product))
        self.assertFalse(can_review(self.user, make_product(name="Other")))

    def test_non_buyer_is_refused(self):
        with self.assertRaises(ReviewError):
            submit_review(self.user, self.product, 5, "great")
        self.assertFalse(Review.objects.exists())

    def test_reviewing_twice_updates_the_same_review(self):
        paid_order(self.user, self.product)
        submit_review(self.user, self.product, 5, "great")
        submit_review(self.user, self.product, 2, "changed my mind")
        review = Review.objects.get()
        self.assertEqual((review.rating, review.comment), (2, "changed my mind"))

    def test_rating_range_is_enforced_by_the_database(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Review.objects.create(product=self.product, user=self.user, rating=6)


class ReviewPageTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("ada", password="x")
        self.product = make_product()
        self.url = reverse("review_product", args=[self.product.pk])
        self.page = reverse("product", args=[self.product.pk])

    def test_requires_login_and_post(self):
        self.assertEqual(self.client.post(self.url, {"rating": 5}).status_code, 302)
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(self.url).status_code, 405)

    def test_buyer_can_review_and_the_page_shows_it(self):
        paid_order(self.user, self.product)
        self.client.force_login(self.user)

        response = self.client.post(self.url, {"rating": 4, "comment": "Solid"}, follow=True)

        self.assertRedirects(response, self.page)
        self.assertContains(response, "Solid")
        self.assertContains(response, "4.0 out of 5")
        self.assertContains(response, "your review was saved")

    def test_non_buyer_sees_an_error_and_no_form(self):
        self.client.force_login(self.user)
        response = self.client.post(self.url, {"rating": 5}, follow=True)
        self.assertContains(response, "Only customers who bought")
        self.assertNotContains(response, "Save review")
        self.assertFalse(Review.objects.exists())

    def test_invalid_rating_is_rejected(self):
        paid_order(self.user, self.product)
        self.client.force_login(self.user)
        response = self.client.post(self.url, {"rating": 9}, follow=True)
        self.assertContains(response, "choose a rating")
        self.assertFalse(Review.objects.exists())

    def test_form_only_appears_for_buyers(self):
        self.client.force_login(self.user)
        self.assertNotContains(self.client.get(self.page), "Save review")
        paid_order(self.user, self.product)
        self.assertContains(self.client.get(self.page), "Save review")

    def test_html_in_a_comment_is_escaped(self):
        paid_order(self.user, self.product)
        self.client.force_login(self.user)
        self.client.post(self.url, {"rating": 5, "comment": "<script>alert(1)</script>"})
        response = self.client.get(self.page)
        self.assertNotContains(response, "<script>alert(1)</script>")
        self.assertContains(response, "&lt;script&gt;")

    def test_store_shows_the_average_rating(self):
        paid_order(self.user, self.product)
        submit_review(self.user, self.product, 4, "")
        self.assertContains(self.client.get(reverse("store")), "4.0")


class SalesSummaryTests(TestCase):
    TODAY = date(2026, 10, 9)

    def at(self, days_ago, hour=12):
        day = self.TODAY - timedelta(days=days_ago)
        return datetime(day.year, day.month, day.day, hour, tzinfo=UTC)

    def setUp(self):
        self.ada = User.objects.create_user("ada", password="x")
        self.mug = make_product("Mug", "10.00", stock=50)
        self.lamp = make_product("Lamp", "40.00", stock=2)

    def test_revenue_is_items_minus_discounts_by_payment_day(self):
        paid_order(self.ada, self.mug, 3, when=self.at(0))  # 30.00
        paid_order(self.ada, self.lamp, 1, when=self.at(0), discount="5.00")  # 40 - 5
        paid_order(self.ada, self.mug, 2, when=self.at(2))  # 20.00

        summary = sales_summary(7, today=self.TODAY)

        by_day = {point.day: point for point in summary.series}
        self.assertEqual(by_day[self.TODAY].revenue, Decimal("65.00"))
        self.assertEqual(by_day[self.TODAY].orders, 2)
        self.assertEqual(by_day[self.TODAY - timedelta(days=2)].revenue, Decimal("20.00"))
        self.assertEqual((summary.revenue, summary.orders), (Decimal("85.00"), 3))
        self.assertEqual(summary.average_order, Decimal("28.33"))

    def test_days_without_sales_are_zero_filled(self):
        summary = sales_summary(30, today=self.TODAY)
        self.assertEqual(len(summary.series), 30)
        self.assertEqual(summary.series[0].day, self.TODAY - timedelta(days=29))
        self.assertTrue(all(point.revenue == 0 for point in summary.series))
        self.assertIsNone(summary.average_order)

    def test_only_paid_orders_inside_the_range_count(self):
        paid_order(self.ada, self.mug, 1, when=self.at(40))  # too old
        pending = Order.objects.create(
            customer=customer_for_user(self.ada), status=Order.Status.PENDING, paid_at=self.at(0)
        )
        OrderItem.objects.create(order=pending, product=self.mug, quantity=9)
        self.assertEqual(sales_summary(30, today=self.TODAY).revenue, Decimal("0.00"))

    def test_top_products_and_low_stock(self):
        paid_order(self.ada, self.mug, 3, when=self.at(1))
        paid_order(self.ada, self.lamp, 1, when=self.at(1))
        summary = sales_summary(30, today=self.TODAY)
        self.assertEqual([p["product__name"] for p in summary.top_products], ["Lamp", "Mug"])
        self.assertEqual([p.name for p in summary.low_stock], ["Lamp"])

    def test_used_coupons_are_listed(self):
        coupon = make_coupon("SAVE10")
        Coupon.objects.filter(pk=coupon.pk).update(used_count=3)
        self.assertEqual([c.code for c in sales_summary(7, today=self.TODAY).coupons], ["SAVE10"])


class ChartGeometryTests(TestCase):
    def series(self, revenues):

        start = date(2026, 9, 1)
        return [DayPoint(start + timedelta(days=i), Decimal(r), 1) for i, r in enumerate(revenues)]

    def test_nice_ceiling_rounds_up_to_clean_steps(self):
        self.assertEqual(nice_ceiling(Decimal("0")), (4.0, 1.0))
        self.assertEqual(nice_ceiling(Decimal("85")), (100.0, 25.0))
        self.assertEqual(nice_ceiling(Decimal("1234")), (2000.0, 500.0))

    def test_columns_are_capped_at_24px_and_zero_days_have_no_mark(self):
        chart = bar_chart(self.series(["0", "50", "100"]))
        self.assertEqual([bool(bar["path"]) for bar in chart["bars"]], [False, True, True])
        # Three columns have very wide bands, so the 24px cap is what limits the width.
        path = chart["bars"][1]["path"]
        left = float(path[1:].split(",")[0])
        right = float(path.split("H")[1].split()[0]) + 4  # H stops one 4px corner short
        self.assertAlmostEqual(right - left, 24, delta=0.2)

    def test_axis_has_five_ticks_and_three_day_labels(self):
        chart = bar_chart(self.series(["10"] * 30))
        self.assertEqual(len(chart["ticks"]), 5)
        self.assertEqual(len(chart["x_labels"]), 3)

    def test_empty_series_does_not_crash(self):
        chart = bar_chart([])
        self.assertEqual(chart["bars"], [])


class DashboardViewTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            "boss", password="x", is_staff=True, is_superuser=True
        )
        self.shopper = User.objects.create_user("ada", password="x")
        product = make_product("Mug", "10.00")
        paid_order(self.shopper, product, quantity=3)
        self.url = reverse("dashboard")

    def test_anonymous_and_non_staff_are_sent_to_the_admin_login(self):
        for client in (self.client,):
            response = client.get(self.url)
            self.assertEqual(response.status_code, 302)
            self.assertIn("/admin/login/", response["Location"])
        self.client.force_login(self.shopper)
        self.assertEqual(self.client.get(self.url).status_code, 302)

    def test_staff_sees_revenue_chart_and_table(self):
        self.client.force_login(self.staff)
        response = self.client.get(self.url)
        self.assertContains(response, "Sales dashboard")
        self.assertContains(response, "$30.00")
        self.assertContains(response, 'class="column"')
        self.assertContains(response, "Table view")
        self.assertContains(response, "Mug")

    def test_range_selector_and_bad_values(self):
        self.client.force_login(self.staff)
        self.assertEqual(len(self.client.get(self.url, {"days": 7}).context["summary"].series), 7)
        self.assertEqual(
            len(self.client.get(self.url, {"days": 999}).context["summary"].series), 30
        )
        self.assertEqual(
            len(self.client.get(self.url, {"days": "x"}).context["summary"].series), 30
        )

    def test_order_changelist_links_to_the_dashboard(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse("admin:orders_order_changelist"))
        self.assertContains(response, reverse("dashboard"))

    def test_coupon_and_review_admin_pages_load(self):
        self.client.force_login(self.staff)
        for name in (
            "orders_coupon_changelist",
            "catalog_review_changelist",
            "orders_order_changelist",
        ):
            self.assertEqual(self.client.get(reverse(f"admin:{name}")).status_code, 200)


class SeedDemoTests(TestCase):
    def run_seed(self):
        call_command("seed_demo", stdout=StringIO())

    def test_creates_demo_data_that_feeds_the_dashboard_and_is_repeatable(self):
        self.run_seed()
        counts = (
            Product.objects.count(),
            Coupon.objects.count(),
            Order.objects.filter(status=Order.Status.PAID).count(),
            Review.objects.count(),
        )
        self.assertEqual(counts[0], 12)
        self.assertEqual(counts[1], 2)
        self.assertGreater(counts[2], 0)
        self.assertGreater(counts[3], 0)

        self.run_seed()
        again = (
            Product.objects.count(),
            Coupon.objects.count(),
            Order.objects.filter(status=Order.Status.PAID).count(),
            Review.objects.count(),
        )
        self.assertEqual(counts, again)
        self.assertGreater(sales_summary(30).revenue, 0)

    def test_demo_buyers_cannot_log_in(self):
        self.run_seed()
        self.assertFalse(User.objects.get(username="alice").has_usable_password())


class SentrySwitchTests(TestCase):
    """Sentry is only initialised when SENTRY_DSN is set. Runs in a subprocess because
    settings are read once, at import."""

    def initialised(self, dsn):
        env = {**os.environ, "SENTRY_DSN": dsn, "DJANGO_SETTINGS_MODULE": "ecommerce.settings"}
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import django, sentry_sdk; django.setup(); print(sentry_sdk.is_initialized())",
            ],
            env=env,
            cwd=Path(settings.BASE_DIR),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip().splitlines()[-1] == "True"

    def test_off_without_a_dsn_and_on_with_one(self):
        self.assertFalse(self.initialised(""))
        self.assertTrue(self.initialised("https://public@o0.ingest.sentry.io/0"))
