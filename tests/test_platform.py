"""Tests for background tasks and the health endpoint."""

import json
from decimal import Decimal
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import AnonymousUser, User
from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.services import customer_for_user
from catalog.models import Product
from catalog.tasks import notify_low_stock
from orders.models import Order, OrderItem
from orders.services import start_checkout
from orders.tasks import send_order_confirmation
from payments.services import complete_payment

SHIPPING = {"address": "1 Road", "city": "Pune", "state": "MH", "zipcode": "411001"}


def make_product(name="Tee", price="10.00", stock=10, description=""):
    return Product.objects.create(
        name=name, price=Decimal(price), stock=stock, description=description
    )


def make_paid_order(user, product, quantity=2):
    order = Order.objects.create(customer=customer_for_user(user), status=Order.Status.PAID)
    OrderItem.objects.create(order=order, product=product, quantity=quantity)
    return order


class EagerTasksMixin:
    """Task tests need jobs to run inline, which is the default when no broker is set.

    With a broker configured, run them with CELERY_TASK_ALWAYS_EAGER=true.
    """

    def setUp(self):
        super().setUp()
        if not settings.CELERY_TASK_ALWAYS_EAGER:
            self.skipTest("Set CELERY_TASK_ALWAYS_EAGER=true to run task tests with a broker")
        cache.clear()


class HealthTests(EagerTasksMixin, TestCase):
    def test_healthy(self):
        response = self.client.get(reverse("health"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok", "database": "ok", "cache": "ok"})

    def test_cache_failure_is_503_without_leaking_details(self):
        with patch("core.health.cache.set", side_effect=ConnectionError("redis://secret@host")):
            response = self.client.get(reverse("health"))
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["cache"], "error")
        self.assertNotIn("secret", response.content.decode())


@override_settings(ADMIN_EMAIL="admin@example.com", LOW_STOCK_THRESHOLD=5)
class BackgroundTaskTests(EagerTasksMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.product = make_product(price="10.00", stock=6)

    def pending_order(self, quantity=2):
        order = start_checkout(
            user=AnonymousUser(),
            guest_cart_raw=json.dumps({str(self.product.pk): {"quantity": quantity}}),
            total=Decimal("10.00") * quantity,
            name="Ada",
            email="ada@example.com",
            shipping=SHIPPING,
        )
        order.payment_session_id = "cs_1"
        order.save()
        return order

    def test_payment_sends_confirmation_and_low_stock_alert_after_commit(self):
        order = self.pending_order(quantity=2)  # leaves 4, under the threshold of 5

        with self.captureOnCommitCallbacks(execute=True):
            complete_payment("cs_1", 2000)

        subjects = {message.subject: message for message in mail.outbox}
        confirmation = subjects[f"Order #{order.pk} confirmed"]
        self.assertEqual(confirmation.to, ["ada@example.com"])
        self.assertIn("2 x Tee", confirmation.body)
        self.assertEqual(subjects["Low stock: Tee"].to, ["admin@example.com"])

    def test_no_emails_before_commit(self):
        self.pending_order()
        complete_payment("cs_1", 2000)
        self.assertEqual(mail.outbox, [])

    def test_no_low_stock_alert_when_stock_is_healthy(self):
        self.product.stock = 50
        self.product.save()
        self.pending_order()
        with self.captureOnCommitCallbacks(execute=True):
            complete_payment("cs_1", 2000)
        self.assertEqual([m.subject for m in mail.outbox if "Low stock" in m.subject], [])

    def test_broker_outage_does_not_fail_the_payment(self):
        order = self.pending_order()
        with (
            patch("orders.tasks.send_order_confirmation.delay", side_effect=OSError("no broker")),
            self.assertLogs("core.tasks_util", level="ERROR"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            complete_payment("cs_1", 2000)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.PAID)

    def test_confirmation_skips_orders_that_are_not_paid(self):
        order = self.pending_order()
        send_order_confirmation(order.pk)
        self.assertEqual(mail.outbox, [])

    def test_low_stock_task_ignores_healthy_stock(self):
        notify_low_stock(self.product.pk)
        self.assertEqual(mail.outbox, [])

    def test_confirmation_for_user_account_order(self):
        user = User.objects.create_user("ada", password="x", email="ada@example.com")
        order = make_paid_order(user, self.product)
        send_order_confirmation(order.pk)
        self.assertEqual(mail.outbox[0].to, ["ada@example.com"])


class BeatScheduleTests(TestCase):
    def test_stuck_refunds_are_retried_on_a_schedule(self):
        from ecommerce.celery import app

        entry = settings.CELERY_BEAT_SCHEDULE["retry-stuck-refunds"]

        self.assertIn(entry["task"], app.tasks)
        self.assertEqual(entry["task"], "payments.tasks.retry_pending_refunds")
        self.assertGreater(entry["schedule"], 0)


class EnvFileTests(TestCase):
    """`.env` is read by python-dotenv in settings; real environment variables must win."""

    def load(self, text, **environ):
        import os
        import tempfile
        from pathlib import Path

        from dotenv import load_dotenv

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / ".env"
            path.write_text(text)
            with patch.dict(os.environ, environ):
                os.environ.pop("ENVTEST_B", None)
                load_dotenv(path)
                loaded = {k: v for k, v in os.environ.items() if k.startswith("ENVTEST_")}
                os.environ.pop("ENVTEST_B", None)
                return loaded

    def test_reads_values_and_keeps_real_environment_variables(self):
        loaded = self.load("ENVTEST_A=from-file\nENVTEST_B='two words'\n", ENVTEST_A="from-env")
        self.assertEqual(loaded, {"ENVTEST_A": "from-env", "ENVTEST_B": "two words"})
