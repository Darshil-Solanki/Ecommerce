"""Tests for the fixes listed in changes.txt: rate limits, redirects, proxies, CSP, cart recovery,
guest order adoption, extra webhook events, deployment checks and logging."""

import io
import json
import logging
import os
import re
import subprocess
import sys
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.contrib import admin
from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache
from django.core.checks import run_checks
from django.core.management import call_command
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import Customer
from accounts.services import customer_for_user, mark_verified
from catalog.models import Product
from core.throttle import allow, client_ip
from ecommerce.log_config import ThrottledSMTPHandler, _build_handlers
from orders.cart import open_cart
from orders.models import Order, OrderItem, ShippingAddress
from orders.services import expire_stale_orders
from payments.models import Refund
from tests.test_storefront import STRIPE, signed_header, stripe_event

ROOT = Path(__file__).resolve().parent.parent
D = Decimal


def make_user(name="ada", email="ada@example.com"):
    return User.objects.create_user(name, email=email, password="pw-12345-xyz")


def pending_order(user=None, *, age_hours=0, quantity=2, stock=5):
    product = Product.objects.create(name="Tee", price=D("10.00"), stock=stock)
    customer = (
        customer_for_user(user) if user else Customer.objects.create(name="G", email="g@x.com")
    )
    order = Order.objects.create(
        customer=customer,
        status=Order.Status.PENDING,
        pending_since=timezone.now() - timedelta(hours=age_hours),
        payment_session_id="cs_1",
    )
    OrderItem.objects.create(order=order, product=product, quantity=quantity)
    return order


def run_python(code, **env):
    """Import the settings in a clean process, since they are read once at start-up."""
    base = {k: v for k, v in os.environ.items() if not k.startswith(("DJANGO_", "STRIPE_"))}
    base.update({"DJANGO_SETTINGS_MODULE": "ecommerce.settings", **env})
    return subprocess.run(
        [sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {str(ROOT)!r})\n{code}"],
        capture_output=True,
        text=True,
        env=base,
        cwd=ROOT,
        timeout=60,
    )


class CacheClearedTestCase(TestCase):
    def setUp(self):
        super().setUp()
        cache.clear()


class OpenRedirectTests(CacheClearedTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(make_user())

    def test_resend_ignores_an_off_site_next(self):
        response = self.client.post(
            reverse("resend_verification"), {"next": "https://evil.example/"}
        )
        self.assertRedirects(response, reverse("store"))

    def test_resend_keeps_an_on_site_next(self):
        response = self.client.post(reverse("resend_verification"), {"next": "/orders/"})
        self.assertEqual(response["Location"], "/orders/")


class RateLimitTests(CacheClearedTestCase):
    def test_repeated_logins_for_one_username_are_blocked(self):
        make_user()
        for _ in range(10):
            response = self.client.post(reverse("login"), {"username": "ada", "password": "bad"})
            self.assertEqual(response.status_code, 200)

        response = self.client.post(
            reverse("login"), {"username": "ada", "password": "pw-12345-xyz"}
        )

        self.assertEqual(response.status_code, 429)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_one_address_cannot_try_many_usernames(self):
        for number in range(20):
            self.client.post(reverse("login"), {"username": f"u{number}", "password": "bad"})
        response = self.client.post(reverse("login"), {"username": "another", "password": "bad"})
        self.assertEqual(response.status_code, 429)

    def test_a_normal_login_still_works(self):
        make_user()
        response = self.client.post(
            reverse("login"), {"username": "ada", "password": "pw-12345-xyz"}
        )
        self.assertEqual(response.status_code, 302)

    def test_sign_ups_are_limited_per_address(self):
        for number in range(10):
            self.client.post(reverse("register"), {"username": f"x{number}"})
        response = self.client.post(reverse("register"), {"username": "late"})
        self.assertEqual(response.status_code, 429)

    def test_reviews_are_limited_per_user(self):
        user = make_user()
        product = Product.objects.create(name="Tee", price=D("1.00"), stock=1)
        self.client.force_login(user)
        for _ in range(20):
            self.client.post(reverse("review_product", args=[product.pk]), {"rating": "9"})

        response = self.client.post(
            reverse("review_product", args=[product.pk]), {"rating": "5"}, follow=True
        )

        self.assertContains(response, "too quickly")

    def test_the_counter_survives_a_key_expiring_between_add_and_incr(self):
        with patch("core.throttle.cache.incr", side_effect=ValueError):
            self.assertTrue(allow("k", 1, 60))


class ClientIpTests(TestCase):
    def request(self, forwarded=None):
        meta = {"REMOTE_ADDR": "10.0.0.1"}
        if forwarded:
            meta["HTTP_X_FORWARDED_FOR"] = forwarded
        return RequestFactory().get("/", **meta)

    def test_forwarded_header_is_ignored_without_trusted_proxies(self):
        self.assertEqual(client_ip(self.request("6.6.6.6")), "10.0.0.1")

    @override_settings(TRUSTED_PROXY_COUNT=1)
    def test_one_proxy_means_the_last_entry_is_the_client(self):
        # The client may send its own fake first entry; our proxy appended the real one.
        self.assertEqual(client_ip(self.request("6.6.6.6, 203.0.113.9")), "203.0.113.9")

    @override_settings(TRUSTED_PROXY_COUNT=2)
    def test_two_proxies(self):
        self.assertEqual(client_ip(self.request("fake, 203.0.113.9, 10.1.1.1")), "203.0.113.9")

    @override_settings(TRUSTED_PROXY_COUNT=2)
    def test_a_short_header_falls_back_to_the_connection_address(self):
        self.assertEqual(client_ip(self.request("203.0.113.9")), "10.0.0.1")


class PlaceholderImageTests(TestCase):
    def test_products_without_a_picture_show_the_placeholder(self):
        Product.objects.create(name="Tee", price=D("1.00"), stock=1)

        response = self.client.get(reverse("store"))

        self.assertContains(response, "images/placeholder.png")
        self.assertNotContains(response, 'src=""')


class CancelPendingOrderTests(CacheClearedTestCase):
    def setUp(self):
        super().setUp()
        self.user = make_user()
        self.client.force_login(self.user)

    def test_cancelling_returns_the_items_to_the_cart(self):
        order = pending_order(self.user)

        response = self.client.post(reverse("cancel_order", args=[order.pk]))

        self.assertRedirects(response, reverse("cart"))
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.CANCELLED)
        self.assertEqual(open_cart(customer_for_user(self.user)).orderitem_set.get().quantity, 2)

    def test_the_cart_page_warns_about_a_waiting_order(self):
        order = pending_order(self.user)
        self.assertContains(self.client.get(reverse("cart")), f"Order #{order.pk} is waiting")

    def test_detail_page_offers_the_cancel_button_only_while_pending(self):
        order = pending_order(self.user)
        self.assertContains(
            self.client.get(reverse("order_detail", args=[order.pk])), "Cancel and return"
        )
        Order.objects.filter(pk=order.pk).update(status=Order.Status.PAID)
        self.assertNotContains(
            self.client.get(reverse("order_detail", args=[order.pk])), "Cancel and return"
        )

    def test_a_paid_order_cannot_be_cancelled(self):
        order = pending_order(self.user)
        Order.objects.filter(pk=order.pk).update(status=Order.Status.PAID)
        self.client.post(reverse("cancel_order", args=[order.pk]))
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.PAID)

    def test_someone_elses_order_is_a_404(self):
        order = pending_order(make_user("bob", "bob@example.com"))
        self.assertEqual(
            self.client.post(reverse("cancel_order", args=[order.pk])).status_code, 404
        )

    def test_get_is_not_allowed(self):
        order = pending_order(self.user)
        self.assertEqual(self.client.get(reverse("cancel_order", args=[order.pk])).status_code, 405)


class StaleOrderTests(TestCase):
    def test_old_checkouts_are_released_and_fresh_ones_kept(self):
        user = make_user()
        old = pending_order(user, age_hours=30)
        fresh = pending_order(make_user("bob", "bob@example.com"), age_hours=1)

        self.assertEqual(expire_stale_orders(), 1)

        old.refresh_from_db(), fresh.refresh_from_db()
        self.assertEqual(old.status, Order.Status.CANCELLED)
        self.assertEqual(fresh.status, Order.Status.PENDING)
        self.assertEqual(open_cart(customer_for_user(user)).orderitem_set.count(), 1)

    def test_orders_from_before_the_field_existed_use_their_creation_date(self):
        order = pending_order(make_user(), age_hours=0)
        Order.objects.filter(pk=order.pk).update(
            pending_since=None, date_ordered=timezone.now() - timedelta(hours=40)
        )
        self.assertEqual(expire_stale_orders(), 1)

    def test_the_job_is_scheduled_and_runs(self):
        from django.conf import settings

        from ecommerce.celery import app

        entry = settings.CELERY_BEAT_SCHEDULE["expire-stale-orders"]
        self.assertIn(entry["task"], app.tasks)
        pending_order(make_user(), age_hours=30)
        self.assertEqual(app.tasks[entry["task"]](), 1)

    def test_starting_checkout_stamps_the_time(self):
        from orders.services import start_checkout

        user = make_user()
        product = Product.objects.create(name="Tee", price=D("10.00"), stock=5, digital=True)
        from orders.cart import change_quantity

        change_quantity(user, product, "add")
        order = start_checkout(user=user, total=D("10.00"))
        self.assertLess(timezone.now() - order.pending_since, timedelta(minutes=1))


class OrderAdminTests(TestCase):
    def test_money_and_status_fields_cannot_be_edited_by_hand(self):
        model_admin = admin.site._registry[Order]
        for field in ("status", "amount_paid", "payment_intent_id", "customer"):
            self.assertIn(field, model_admin.get_readonly_fields(None), field)


class GuestOrderAdoptionTests(TestCase):
    def guest_order(self, email="ada@example.com"):
        guest = Customer.objects.create(name="Ada", email=email)
        order = Order.objects.create(customer=guest, status=Order.Status.PAID)
        ShippingAddress.objects.create(
            customer=guest, order=order, address="1 Road", city="P", state="M", zipcode="1"
        )
        return guest, order

    def test_verifying_the_address_moves_guest_orders_onto_the_account(self):
        user = make_user()
        guest, order = self.guest_order("ADA@example.com")

        mark_verified(user)

        order.refresh_from_db()
        self.assertEqual(order.customer, customer_for_user(user))
        self.assertEqual(order.shippingaddress_set.get().customer, customer_for_user(user))
        self.assertFalse(Customer.objects.filter(pk=guest.pk).exists())

    def test_an_unverified_account_cannot_claim_orders(self):
        user = make_user()
        customer_for_user(user)
        _, order = self.guest_order()
        self.assertNotEqual(order.customer, customer_for_user(user))

    def test_other_addresses_are_left_alone(self):
        user = make_user()
        guest, order = self.guest_order("someone@else.com")
        mark_verified(user)
        order.refresh_from_db()
        self.assertEqual(order.customer, guest)


class CustomerEmailSyncTests(TestCase):
    def test_a_changed_account_email_reaches_the_customer_and_must_be_verified_again(self):
        user = make_user()
        mark_verified(user)
        user.email = "new@example.com"
        user.save()

        customer = customer_for_user(user)

        self.assertEqual(customer.email, "new@example.com")
        self.assertFalse(customer.email_verified)


class PasswordResetLinkTests(CacheClearedTestCase):
    @override_settings(
        SITE_URL="https://shop.example.com", ALLOWED_HOSTS=["evil.test", "testserver"]
    )
    def test_link_uses_site_url_not_the_host_header(self):
        make_user()

        self.client.post(
            reverse("password_reset"), {"email": "ada@example.com"}, HTTP_HOST="evil.test"
        )

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("https://shop.example.com/accounts/password-reset/", mail.outbox[0].body)
        self.assertNotIn("evil.test", mail.outbox[0].body)


@override_settings(DEBUG=False)
class ContentSecurityPolicyTests(TestCase):
    def test_header_is_sent_and_inline_scripts_carry_its_nonce(self):
        response = self.client.get(reverse("store"))

        header = response["Content-Security-Policy"]
        nonce = re.search(r"'nonce-([^']+)'", header).group(1)
        self.assertIn("object-src 'none'", header)
        self.assertContains(response, f'nonce="{nonce}"')

    def test_the_nonce_changes_on_every_request(self):
        first = self.client.get(reverse("store"))["Content-Security-Policy"]
        second = self.client.get(reverse("store"))["Content-Security-Policy"]
        self.assertNotEqual(first, second)

    def test_pages_load_bootstrap_from_this_site_only(self):
        body = self.client.get(reverse("store")).content.decode()
        self.assertIn("vendor/bootstrap/bootstrap.min.css", body)
        self.assertNotIn("cdn.jsdelivr.net", body)
        self.assertNotIn("jquery", body.lower())

    def test_the_vendored_files_are_in_the_static_folder(self):
        for name in ("bootstrap.min.css", "bootstrap.bundle.min.js"):
            self.assertTrue((ROOT / "static/vendor/bootstrap" / name).stat().st_size > 10_000)


class ErrorPageTests(TestCase):
    def test_a_missing_page_uses_the_store_layout(self):
        response = self.client.get("/no/such/page/")
        self.assertContains(response, "Page not found", status_code=404)
        self.assertContains(response, "E-Commerce", status_code=404)


class DeploymentCheckTests(TestCase):
    def ids(self):
        messages = run_checks(include_deployment_checks=True)
        return {message.id for message in messages if message.id.startswith("ecommerce.")}

    @override_settings(DEBUG=True, SITE_URL="https://shop.example.com")
    def test_debug_with_a_public_url_is_an_error(self):
        self.assertIn("ecommerce.E001", self.ids())

    @override_settings(DEBUG=True, SITE_URL="http://localhost:8000")
    def test_local_debug_is_fine(self):
        self.assertEqual(self.ids(), set())

    @override_settings(
        DEBUG=False,
        SITE_URL="http://shop.example.com",
        REDIS_URL="",
        TRUSTED_PROXY_COUNT=0,
        SECURE_PROXY_SSL_HEADER=None,
    )
    def test_production_without_redis_https_or_proxy_settings_warns(self):
        self.assertEqual(self.ids(), {"ecommerce.W001", "ecommerce.W002", "ecommerce.W003"})

    @override_settings(
        DEBUG=False,
        SITE_URL="https://shop.example.com",
        REDIS_URL="redis://x",
        TRUSTED_PROXY_COUNT=1,
    )
    def test_a_complete_production_setup_is_quiet(self):
        self.assertEqual(self.ids(), set())


class SettingsStartupTests(TestCase):
    def test_a_zero_decimal_currency_is_refused(self):
        result = run_python("import ecommerce.settings", DJANGO_DEBUG="true", STRIPE_CURRENCY="jpy")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("two decimals", result.stderr)

    def test_loopback_is_always_an_allowed_host_for_the_health_check(self):
        result = run_python(
            "import ecommerce.settings as s; print(s.ALLOWED_HOSTS)",
            DJANGO_DEBUG="false",
            DJANGO_SECRET_KEY="x",
            DJANGO_ALLOWED_HOSTS="shop.example.com",
        )
        self.assertIn("127.0.0.1", result.stdout, result.stderr)

    def test_proxy_and_hsts_settings_come_from_the_environment(self):
        result = run_python(
            "import ecommerce.settings as s; "
            "print(s.SECURE_PROXY_SSL_HEADER, s.SECURE_SSL_REDIRECT, s.SECURE_HSTS_SECONDS, "
            "s.SECURE_HSTS_INCLUDE_SUBDOMAINS)",
            DJANGO_DEBUG="false",
            DJANGO_SECRET_KEY="x",
            DJANGO_BEHIND_PROXY="true",
            DJANGO_SSL_REDIRECT="true",
            DJANGO_HSTS_SECONDS="86400",
            DJANGO_HSTS_INCLUDE_SUBDOMAINS="true",
        )
        self.assertIn(
            "('HTTP_X_FORWARDED_PROTO', 'https') True 86400 True", result.stdout, result.stderr
        )

    def test_mail_settings_support_implicit_ssl_and_a_separate_sender(self):
        result = run_python(
            "import ecommerce.settings as s; "
            "print(s.EMAIL_USE_SSL, s.EMAIL_USE_TLS, s.DEFAULT_FROM_EMAIL)",
            DJANGO_DEBUG="true",
            EMAIL_HOST="smtp.example.com",
            EMAIL_USE_SSL="true",
            DJANGO_DEFAULT_FROM_EMAIL="shop@example.com",
        )
        self.assertIn("True False shop@example.com", result.stdout, result.stderr)

    def test_csp_can_be_report_only_or_off(self):
        code = (
            "import ecommerce.settings as s; "
            "print(hasattr(s,'SECURE_CSP'), hasattr(s,'SECURE_CSP_REPORT_ONLY'))"
        )
        self.assertIn(
            "False True", run_python(code, DJANGO_CSP="report", DJANGO_DEBUG="true").stdout
        )
        self.assertIn("False False", run_python(code, DJANGO_CSP="off", DJANGO_DEBUG="true").stdout)


class MoreWebhookEventTests(TestCase):
    def send(self, payload):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                reverse("stripe_webhook"),
                payload,
                content_type="application/json",
                HTTP_STRIPE_SIGNATURE=signed_header(payload),
            )

    @override_settings(**STRIPE)
    def test_a_delayed_payment_completes_the_order_when_it_clears(self):
        order = pending_order()
        order.payment_session_id = "cs_late"
        order.save()

        # the first event arrives unpaid and must not fulfil anything
        self.send(
            stripe_event(
                "checkout.session.completed", "cs_late", amount_total=2000, payment_status="unpaid"
            )
        )
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.PENDING)

        self.send(
            stripe_event("checkout.session.async_payment_succeeded", "cs_late", amount_total=2000)
        )
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.PAID)

    @override_settings(**STRIPE)
    def test_a_failed_delayed_payment_releases_the_order(self):
        user = make_user()
        order = pending_order(user)
        order.payment_session_id = "cs_bad"
        order.save()

        self.send(stripe_event("checkout.session.async_payment_failed", "cs_bad"))

        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.CANCELLED)
        self.assertEqual(open_cart(customer_for_user(user)).orderitem_set.count(), 1)

    @override_settings(**STRIPE)
    def test_a_refund_stripe_reports_as_failed_is_marked_failed(self):
        order = pending_order()
        Order.objects.filter(pk=order.pk).update(status=Order.Status.PAID, amount_paid=D("20.00"))
        refund = Refund.objects.create(order=order, amount=D("5.00"))
        payload = json.dumps(
            {
                "id": "evt_1",
                "object": "event",
                "type": "refund.failed",
                "data": {
                    "object": {
                        "id": "re_bad",
                        "object": "refund",
                        "amount": 500,
                        "status": "failed",
                        "payment_intent": "pi_1",
                        "metadata": {"refund_id": str(refund.pk)},
                    }
                },
            }
        ).encode()

        with self.assertLogs("payments.refunds", level="CRITICAL"):
            self.send(payload)

        refund.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.FAILED)
        self.assertEqual(refund.provider_id, "re_bad")


class CriticalMailThrottleTests(TestCase):
    def setUp(self):
        cache.clear()
        self.handler = ThrottledSMTPHandler(
            mailhost="localhost", fromaddr="a@x", toaddrs=["b@x"], subject="s", window=300
        )

    def record(self, text):
        return logging.LogRecord("t", logging.CRITICAL, __file__, 1, text, None, None)

    def test_the_same_message_is_mailed_once_per_window(self):
        with patch("logging.handlers.SMTPHandler.emit") as send:
            for _ in range(3):
                self.handler.emit(self.record("disk on fire"))
            self.handler.emit(self.record("a different problem"))
        self.assertEqual(send.call_count, 2)

    def test_it_still_throttles_when_the_cache_is_down(self):
        with (
            patch("logging.handlers.SMTPHandler.emit") as send,
            patch("ecommerce.log_config.cache.add", side_effect=RuntimeError),
        ):
            self.handler.emit(self.record("x"))
            self.handler.emit(self.record("x"))
        self.assertEqual(send.call_count, 1)

    def test_expired_entries_are_dropped_from_the_fallback_table(self):
        self.handler._last_sent = {"old": -10_000.0}
        with (
            patch("logging.handlers.SMTPHandler.emit"),
            patch("ecommerce.log_config.cache.add", side_effect=RuntimeError),
        ):
            self.handler.emit(self.record("new"))
        self.assertNotIn("old", self.handler._last_sent)


class LogDestinationTests(TestCase):
    def test_stdout_mode_writes_no_files(self):
        with patch.dict(os.environ, {"LOG_TO_STDOUT": "true"}):
            handlers = _build_handlers()
        self.assertEqual([type(h) for h in handlers[:1]], [logging.StreamHandler])
        self.assertFalse(any(isinstance(h, logging.FileHandler) for h in handlers))

    def test_default_mode_writes_rotating_files(self):
        with patch.dict(os.environ, {"LOG_TO_STDOUT": ""}):
            handlers = _build_handlers()
        self.assertTrue(any(isinstance(h, logging.FileHandler) for h in handlers))


class HealthFailureTests(TestCase):
    def test_a_database_failure_is_a_503(self):
        broken = MagicMock(side_effect=RuntimeError("down"))
        with (
            patch("core.health.connection.cursor", broken),
            self.assertLogs("core.health", "ERROR"),
        ):
            response = self.client.get(reverse("health"))
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["database"], "error")


class RetryCommandOutputTests(TestCase):
    def test_command_runs_with_nothing_to_do(self):
        out = io.StringIO()
        call_command("retry_refunds", stdout=out)
        self.assertTrue(out.getvalue())


class CouponLimitTests(CacheClearedTestCase):
    """A coupon use is taken when checkout starts, not only when payment lands."""

    def setUp(self):
        super().setUp()
        self.product = Product.objects.create(name="Tee", price=D("50.00"), stock=10, digital=True)

    def coupon(self, **extra):
        from orders.models import Coupon

        return Coupon.objects.create(code="SAVE10", value=D("10"), **extra)

    def checkout(self, user=None, email="ada@example.com", code="SAVE10", add=True):
        from orders.cart import change_quantity
        from orders.services import start_checkout

        if user is None:
            raw = json.dumps({str(self.product.pk): {"quantity": 1}})
            return start_checkout(
                user=type("Anon", (), {"is_authenticated": False})(),
                guest_cart_raw=raw,
                total=D("45.00"),
                name="Ada",
                email=email,
                coupon_code=code,
            )
        if add:
            change_quantity(user, self.product, "add")
        return start_checkout(user=user, total=D("45.00"), coupon_code=code)

    def test_the_last_use_goes_to_the_first_checkout(self):
        from orders.services import CouponError

        self.coupon(max_uses=1)
        self.checkout(email="first@example.com")

        with self.assertRaisesMessage(CouponError, "fully redeemed"):
            self.checkout(email="second@example.com")

    def test_an_abandoned_checkout_gives_the_use_back(self):
        from orders.services import release_order

        self.coupon(max_uses=1)
        first = self.checkout(email="first@example.com")
        release_order(first)

        self.assertIsNotNone(self.checkout(email="second@example.com"))

    def test_per_customer_limit_by_email_for_guests(self):
        from orders.services import CouponError

        self.coupon(max_uses_per_customer=1)
        self.checkout(email="Ada@Example.com")

        with self.assertRaisesMessage(CouponError, "already used"):
            self.checkout(email="ada@example.com")
        self.assertIsNotNone(self.checkout(email="bob@example.com"))

    def test_per_customer_limit_for_an_account_holder(self):
        from orders.services import CouponError, release_order

        self.coupon(max_uses_per_customer=1)
        user = make_user()
        first = self.checkout(user)

        with self.assertRaisesMessage(CouponError, "already used"):
            self.checkout(user)
        from orders.cart import change_quantity

        change_quantity(user, self.product, "remove")  # undo the unit the failed attempt added
        release_order(first)  # the items come back to the cart
        self.assertIsNotNone(self.checkout(user, add=False))

    def test_the_preview_endpoint_applies_the_per_customer_limit(self):
        self.coupon(max_uses_per_customer=1)
        user = make_user()
        self.checkout(user)
        self.client.force_login(user)
        from orders.cart import change_quantity

        change_quantity(user, self.product, "add")

        response = self.client.post(
            reverse("coupon_quote"), json.dumps({"code": "SAVE10"}), content_type="application/json"
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("already used", response.json()["error"])


class DisputeAlertTests(TestCase):
    @override_settings(**STRIPE)
    def test_a_dispute_is_logged_as_critical_with_the_order(self):
        order = pending_order()
        Order.objects.filter(pk=order.pk).update(
            status=Order.Status.PAID, payment_intent_id="pi_disputed"
        )
        payload = json.dumps(
            {
                "id": "evt_d",
                "object": "event",
                "type": "charge.dispute.created",
                "data": {
                    "object": {
                        "id": "dp_1",
                        "object": "dispute",
                        "amount": 2000,
                        "reason": "fraudulent",
                        "payment_intent": "pi_disputed",
                    }
                },
            }
        ).encode()

        with self.assertLogs("payments.services", level="CRITICAL") as logs:
            response = self.client.post(
                reverse("stripe_webhook"),
                payload,
                content_type="application/json",
                HTTP_STRIPE_SIGNATURE=signed_header(payload),
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn(f"order {order.pk}", logs.output[0])
        self.assertIn("20", logs.output[0])


@override_settings(SITE_URL="https://shop.example.com", ALLOWED_HOSTS=["evil.test", "testserver"])
class RobotsAndSitemapTests(TestCase):
    def test_robots_hides_private_pages_and_points_at_the_sitemap(self):
        body = self.client.get("/robots.txt", HTTP_HOST="evil.test").content.decode()

        self.assertIn("Disallow: /admin/", body)
        self.assertIn("Disallow: /orders/", body)
        self.assertIn("Sitemap: https://shop.example.com/sitemap.xml", body)
        self.assertNotIn("evil.test", body)

    def test_sitemap_lists_the_store_and_every_product(self):
        product = Product.objects.create(name="Tee & Co", price=D("1.00"), stock=1)

        response = self.client.get("/sitemap.xml", HTTP_HOST="evil.test")

        self.assertEqual(response["Content-Type"], "application/xml")
        body = response.content.decode()
        self.assertIn("<loc>https://shop.example.com/</loc>", body)
        self.assertIn(f"<loc>https://shop.example.com/products/{product.pk}/</loc>", body)
        self.assertNotIn("evil.test", body)


class CartScriptTests(TestCase):
    def test_errors_are_shown_in_the_page_not_in_a_pop_up(self):
        script = (ROOT / "static/js/cart.js").read_text()
        checkout = (ROOT / "orders/templates/orders/checkout.html").read_text()

        self.assertNotIn("alert(", script)
        self.assertNotIn("alert(", checkout)
        self.assertIn("show_message(", script)
        self.assertContains(self.client.get(reverse("store")), 'id="page-message"')


class SingleServerSettingsTests(TestCase):
    """Settings used when one VPS runs gunicorn + Celery against a SQLite file."""

    def test_sqlite_takes_the_write_lock_up_front_and_uses_wal(self):
        result = run_python(
            "import ecommerce.settings as s; print(s.DATABASES['default']['OPTIONS'])",
            DJANGO_DEBUG="true",
            DATABASE_URL="sqlite:////tmp/never-created.sqlite3",
        )
        self.assertIn("'transaction_mode': 'IMMEDIATE'", result.stdout, result.stderr)
        self.assertIn("journal_mode=WAL", result.stdout)

    def test_other_databases_get_no_sqlite_options(self):
        result = run_python(
            "import ecommerce.settings as s; print(s.DATABASES['default'].get('OPTIONS'))",
            DJANGO_DEBUG="true",
            DATABASE_URL="postgres://u:p@localhost:5432/d",
        )
        self.assertNotIn("IMMEDIATE", result.stdout, result.stderr)

    def test_queue_name_and_cache_prefix_come_from_the_environment(self):
        result = run_python(
            "import ecommerce.settings as s; "
            "print(s.CELERY_TASK_DEFAULT_QUEUE, s.CACHES['default']['KEY_PREFIX'], "
            "s.CELERY_WORKER_HIJACK_ROOT_LOGGER)",
            DJANGO_DEBUG="true",
            CELERY_QUEUE="ecommerce",
            CACHE_KEY_PREFIX="shop",
        )
        self.assertIn("ecommerce shop False", result.stdout, result.stderr)

    def test_workers_keep_the_project_logging_setup(self):
        from ecommerce.celery import app

        self.assertFalse(app.conf.worker_hijack_root_logger)

    def test_external_rotation_uses_a_reopening_handler_and_a_file_prefix(self):
        from logging.handlers import RotatingFileHandler, WatchedFileHandler

        env = {"LOG_TO_STDOUT": "", "LOG_ROTATION": "external", "LOG_FILE_PREFIX": "unit-test-"}
        with patch.dict(os.environ, env):
            handlers = _build_handlers()
        try:
            files = [h for h in handlers if isinstance(h, logging.FileHandler)]
            self.assertTrue(files and all(isinstance(h, WatchedFileHandler) for h in files))
            self.assertFalse(any(isinstance(h, RotatingFileHandler) for h in handlers))
            self.assertEqual(
                {Path(h.baseFilename).name for h in files},
                {"unit-test-app.log", "unit-test-error.log"},
            )
        finally:
            for handler in handlers:
                handler.close()
            for name in ("unit-test-app.log", "unit-test-error.log"):
                (ROOT / "logs" / name).unlink(missing_ok=True)


class ForkedProcessLoggingTests(TestCase):
    """Celery's prefork pool and `gunicorn --preload` fork after logging has started."""

    def test_a_forked_child_still_writes_its_log_records(self):
        import multiprocessing
        import time
        import uuid

        marker = f"forked-child-{uuid.uuid4().hex}"

        def child():
            logging.getLogger("tests.fork").critical(marker)
            time.sleep(1.0)  # the child's listener thread writes in the background

        process = multiprocessing.get_context("fork").Process(target=child)
        process.start()
        process.join(20)

        self.assertEqual(process.exitcode, 0)
        text = "".join(
            path.read_text(errors="replace")
            for path in (ROOT / "logs").glob("*app.log")
            if path.exists()
        )
        self.assertIn(marker, text)
