import json
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import MagicMock, patch

import stripe
from django.contrib.auth.models import User
from django.core import mail
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.services import customer_for_user
from catalog.models import Product
from dashboard.summary import sales_summary
from orders.models import Order, OrderItem
from payments.gateways import RefundFailed
from payments.models import Refund
from payments.refunds import (
    RefundError,
    issue_refund,
    refundable_amount,
    retry_stuck_refunds,
    send_refund,
)
from payments.services import complete_payment
from tests.test_storefront import (
    LOCAL,
    SHIPPING,
    STRIPE,
    fake_session,
    signed_header,
    stripe_event,
)

D = Decimal


def paid_order(
    *, price="10.00", quantity=2, stock=10, paid="20.00", intent="pi_1", email="a@x.com"
):
    product = Product.objects.create(name="Tee", price=D(price), stock=stock)
    customer = customer_for_user(User.objects.create_user(f"u{Order.objects.count()}", email=email))
    order = Order.objects.create(
        customer=customer,
        status=Order.Status.PAID,
        paid_at=timezone.now(),
        amount_paid=D(paid),
        payment_session_id="cs_1",
        payment_intent_id=intent,
    )
    OrderItem.objects.create(order=order, product=product, quantity=quantity)
    return order


def stripe_refund(refund_id="re_1", status="succeeded"):
    return MagicMock(id=refund_id, status=status)


@override_settings(**LOCAL)
class RefundRulesTests(TestCase):
    """Run through the local gateway, so only our own rules are exercised."""

    def test_full_refund_marks_the_order_refunded_and_emails_the_customer(self):
        order = paid_order()

        with self.captureOnCommitCallbacks(execute=True):
            refund = issue_refund(order.pk)

        order.refresh_from_db()
        self.assertEqual(refund.status, Refund.Status.SUCCEEDED)
        self.assertEqual(refund.amount, D("20.00"))
        self.assertEqual(order.status, Order.Status.REFUNDED)
        self.assertEqual(refundable_amount(order), D("0.00"))
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("20.00", mail.outbox[0].body)

    def test_partial_refunds_add_up_and_the_order_stays_paid_until_empty(self):
        order = paid_order()

        issue_refund(order.pk, amount=D("5.00"))
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.PAID)
        self.assertEqual(refundable_amount(order), D("15.00"))

        issue_refund(order.pk, amount=D("15.00"))
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.REFUNDED)

    def test_cannot_refund_more_than_was_paid(self):
        order = paid_order()
        issue_refund(order.pk, amount=D("15.00"))

        with self.assertRaisesMessage(RefundError, "Only $5.00"):
            issue_refund(order.pk, amount=D("6.00"))
        self.assertEqual(Refund.objects.count(), 1)

    def test_nothing_left_to_refund(self):
        order = paid_order()
        issue_refund(order.pk)
        with self.assertRaisesMessage(RefundError, "nothing left"):
            issue_refund(order.pk)

    def test_zero_and_negative_amounts_are_refused(self):
        order = paid_order()
        for amount in ("0", "-1"):
            with self.assertRaises(RefundError):
                issue_refund(order.pk, amount=D(amount))

    def test_order_that_was_never_paid_has_nothing_to_refund(self):
        order = paid_order()
        Order.objects.filter(pk=order.pk).update(amount_paid=None)
        with self.assertRaises(RefundError):
            issue_refund(order.pk)

    def test_a_refund_still_in_flight_counts_against_the_limit(self):
        order = paid_order()
        Refund.objects.create(order=order, amount=D("20.00"), status=Refund.Status.PENDING)

        with self.assertRaises(RefundError):
            issue_refund(order.pk, amount=D("1.00"))

    def test_failed_refunds_do_not_count(self):
        order = paid_order()
        Refund.objects.create(order=order, amount=D("20.00"), status=Refund.Status.FAILED)
        self.assertEqual(refundable_amount(order), D("20.00"))

    def test_restock_returns_items_to_the_shelf_on_a_full_refund(self):
        order = paid_order(quantity=2, stock=3)

        issue_refund(order.pk, restock=True)

        self.assertEqual(Product.objects.get().stock, 5)

    def test_restock_is_refused_for_a_partial_refund(self):
        order = paid_order(stock=3)
        with self.assertRaisesMessage(RefundError, "whole order"):
            issue_refund(order.pk, amount=D("5.00"), restock=True)
        self.assertEqual(Product.objects.get().stock, 3)

    def test_restock_is_refused_when_the_order_is_not_paid(self):
        order = paid_order()
        Order.objects.filter(pk=order.pk).update(status=Order.Status.CANCELLED)
        with self.assertRaisesMessage(RefundError, "paid order"):
            issue_refund(order.pk, restock=True)

    def test_without_restock_stock_is_untouched(self):
        order = paid_order(stock=3)
        issue_refund(order.pk)
        self.assertEqual(Product.objects.get().stock, 3)

    def test_the_staff_member_is_recorded(self):
        order = paid_order()
        staff = User.objects.create_user("boss", is_staff=True)
        self.assertEqual(issue_refund(order.pk, by=staff).created_by, staff)

    def test_sending_a_finished_refund_again_does_nothing(self):
        order = paid_order()
        refund = issue_refund(order.pk)
        with patch("payments.refunds.get_gateway") as gateway:
            send_refund(refund.pk)
        gateway.assert_not_called()

    def test_guest_without_an_email_is_refunded_without_a_mail(self):
        order = paid_order(email="")
        issue_refund(order.pk)
        self.assertEqual(mail.outbox, [])

    def test_notice_is_skipped_for_unfinished_refunds(self):
        from payments.tasks import send_refund_notice

        order = paid_order()
        refund = Refund.objects.create(order=order, amount=D("1.00"))
        send_refund_notice(refund.pk)
        send_refund_notice(99999)
        self.assertEqual(mail.outbox, [])


@override_settings(**STRIPE)
class StripeRefundTests(TestCase):
    @patch("payments.gateways.stripe.Refund.create")
    def test_sends_the_amount_in_cents_with_an_idempotency_key(self, create):
        create.return_value = stripe_refund()
        order = paid_order()

        refund = issue_refund(order.pk, amount=D("12.34"), reason=Refund.Reason.DUPLICATE)

        kwargs = create.call_args.kwargs
        self.assertEqual(kwargs["payment_intent"], "pi_1")
        self.assertEqual(kwargs["amount"], 1234)
        self.assertEqual(kwargs["reason"], "duplicate")
        self.assertEqual(kwargs["idempotency_key"], f"refund-{refund.pk}")
        self.assertEqual(refund.provider_id, "re_1")

    @patch("payments.gateways.stripe.Refund.create")
    def test_reasons_stripe_does_not_know_are_not_sent(self, create):
        create.return_value = stripe_refund()
        issue_refund(paid_order().pk, reason=Refund.Reason.OTHER)
        self.assertIsNone(create.call_args.kwargs["reason"])

    @patch("payments.gateways.stripe.Refund.create")
    def test_a_pending_stripe_refund_is_accepted(self, create):
        create.return_value = stripe_refund(status="pending")
        order = paid_order()
        self.assertEqual(issue_refund(order.pk).status, Refund.Status.SUCCEEDED)

    @patch("payments.gateways.stripe.Refund.create")
    @patch("payments.gateways.stripe.checkout.Session.retrieve")
    def test_older_orders_look_up_the_payment_intent_from_the_session(self, retrieve, create):
        retrieve.return_value = MagicMock(payment_intent="pi_from_session")
        create.return_value = stripe_refund()
        order = paid_order(intent="")

        issue_refund(order.pk)

        self.assertEqual(create.call_args.kwargs["payment_intent"], "pi_from_session")

    @patch("payments.gateways.stripe.checkout.Session.retrieve")
    def test_no_payment_intent_anywhere_fails_cleanly(self, retrieve):
        retrieve.return_value = MagicMock(payment_intent=None)
        order = paid_order(intent="")

        with self.assertLogs("payments.refunds", level="CRITICAL"), self.assertRaises(RefundError):
            issue_refund(order.pk)
        self.assertEqual(Refund.objects.get().status, Refund.Status.FAILED)

    @patch("payments.gateways.stripe.Refund.create")
    def test_provider_error_marks_the_refund_failed_and_frees_the_amount(self, create):
        create.side_effect = stripe.APIConnectionError("boom")
        order = paid_order()

        with self.assertLogs("payments.refunds", level="CRITICAL"), self.assertRaises(RefundError):
            issue_refund(order.pk)

        refund = Refund.objects.get()
        self.assertEqual(refund.status, Refund.Status.FAILED)
        self.assertIn("boom", refund.error)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.PAID)
        self.assertEqual(refundable_amount(order), D("20.00"))
        self.assertEqual(mail.outbox, [])

    @patch("payments.gateways.stripe.Refund.create")
    def test_a_failed_refund_status_from_stripe_is_a_failure(self, create):
        create.return_value = stripe_refund(status="failed")
        with self.assertLogs("payments.refunds", level="CRITICAL"), self.assertRaises(RefundError):
            issue_refund(paid_order().pk)

    @patch("payments.gateways.stripe.Refund.create")
    def test_stuck_refunds_are_retried_with_the_same_key(self, create):
        create.return_value = stripe_refund()
        order = paid_order()
        old = Refund.objects.create(order=order, amount=D("20.00"))
        Refund.objects.filter(pk=old.pk).update(created=timezone.now() - timedelta(minutes=30))
        fresh_order = paid_order()
        Refund.objects.create(order=fresh_order, amount=D("20.00"))

        self.assertEqual(retry_stuck_refunds(), 1)

        self.assertEqual(create.call_args.kwargs["idempotency_key"], f"refund-{old.pk}")
        old.refresh_from_db()
        self.assertEqual(old.status, Refund.Status.SUCCEEDED)

    @patch("payments.gateways.stripe.Refund.create")
    def test_retry_command_reports_how_many_were_sent(self, create):
        create.return_value = stripe_refund()
        order = paid_order()
        stuck = Refund.objects.create(order=order, amount=D("20.00"))
        Refund.objects.filter(pk=stuck.pk).update(created=timezone.now() - timedelta(hours=1))

        out = StringIO()
        call_command("retry_refunds", stdout=out)

        self.assertIn("Retried 1", out.getvalue())

    @patch("payments.gateways.stripe.Refund.create")
    def test_retry_survives_a_provider_failure(self, create):
        create.side_effect = stripe.APIConnectionError("down")
        order = paid_order()
        stuck = Refund.objects.create(order=order, amount=D("20.00"))
        Refund.objects.filter(pk=stuck.pk).update(created=timezone.now() - timedelta(hours=1))

        with self.assertLogs("payments.refunds", level="CRITICAL"):
            self.assertEqual(retry_stuck_refunds(), 0)


@override_settings(**STRIPE)
class AutomaticRefundTests(TestCase):
    """Money taken for an order we cannot honour goes back without waiting for a person."""

    def setUp(self):
        self.product = Product.objects.create(name="Tee", price=D("10.00"), stock=5)
        self.client.cookies["cart"] = json.dumps({str(self.product.pk): {"quantity": 2}})

    def start(self, create):
        create.return_value = fake_session("cs_test_1")
        body = {"form": {"name": "Ada", "email": "ada@example.com", "total": "20.00"}}
        body["shipping"] = SHIPPING
        response = self.client.post(
            reverse("process_order"), json.dumps(body), content_type="application/json"
        )
        self.assertEqual(response.status_code, 200)

    def webhook(self, **kwargs):
        payload = stripe_event(
            "checkout.session.completed", "cs_test_1", payment_intent="pi_9", **kwargs
        )
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                reverse("stripe_webhook"),
                payload,
                content_type="application/json",
                HTTP_STRIPE_SIGNATURE=signed_header(payload),
            )

    @patch("payments.gateways.stripe.Refund.create")
    @patch("payments.gateways.stripe.checkout.Session.create")
    def test_wrong_amount_is_cancelled_and_refunded_in_full(self, create, refund_create):
        refund_create.return_value = stripe_refund()
        self.start(create)

        with self.assertLogs("orders.services", level="ERROR"):
            response = self.webhook(amount_total=500)

        self.assertEqual(response.status_code, 200)
        order = Order.objects.get()
        refund = Refund.objects.get()
        self.assertEqual(order.status, Order.Status.CANCELLED)
        self.assertEqual(order.payment_intent_id, "pi_9")
        self.assertEqual(refund.amount, D("5.00"))  # what Stripe actually took
        self.assertEqual(refund.reason, Refund.Reason.UNFULFILLED)
        self.assertEqual(refund_create.call_args.kwargs["payment_intent"], "pi_9")
        self.assertEqual(refund_create.call_args.kwargs["amount"], 500)

    @patch("payments.gateways.stripe.Refund.create")
    @patch("payments.gateways.stripe.checkout.Session.create")
    def test_out_of_stock_after_payment_is_refunded(self, create, refund_create):
        refund_create.return_value = stripe_refund()
        self.start(create)
        Product.objects.filter(pk=self.product.pk).update(stock=0)

        with self.assertLogs("orders.services", level="ERROR"):
            self.webhook(amount_total=2000)

        self.assertEqual(Order.objects.get().status, Order.Status.CANCELLED)
        self.assertEqual(Refund.objects.get().amount, D("20.00"))
        self.assertEqual(Product.objects.get().stock, 0)

    @patch("payments.gateways.stripe.Refund.create")
    @patch("payments.gateways.stripe.checkout.Session.create")
    def test_a_replayed_webhook_does_not_refund_twice(self, create, refund_create):
        refund_create.return_value = stripe_refund()
        self.start(create)
        Product.objects.filter(pk=self.product.pk).update(stock=0)

        with self.assertLogs("orders.services", level="ERROR"):
            self.webhook(amount_total=2000)
        self.webhook(amount_total=2000)

        self.assertEqual(Refund.objects.count(), 1)
        self.assertEqual(refund_create.call_count, 1)

    @patch("payments.gateways.stripe.Refund.create")
    @patch("payments.gateways.stripe.checkout.Session.create")
    def test_payment_after_the_customer_cancelled_is_refunded(self, create, refund_create):
        refund_create.return_value = stripe_refund()
        self.start(create)
        order = Order.objects.get()
        Order.objects.filter(pk=order.pk).update(status=Order.Status.CANCELLED)

        with self.assertLogs("orders.services", level="ERROR"):
            self.webhook(amount_total=2000)

        self.assertEqual(Refund.objects.get().amount, D("20.00"))
        self.assertEqual(Product.objects.get().stock, 5)

    @patch("payments.gateways.stripe.Refund.create")
    @patch("payments.gateways.stripe.checkout.Session.create")
    def test_when_stripe_refuses_the_alarm_goes_off_and_the_webhook_still_succeeds(
        self, create, refund_create
    ):
        refund_create.side_effect = stripe.APIConnectionError("down")
        self.start(create)
        Product.objects.filter(pk=self.product.pk).update(stock=0)

        with self.assertLogs("payments.refunds", level="CRITICAL"):
            response = self.webhook(amount_total=2000)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Refund.objects.get().status, Refund.Status.FAILED)

    @patch("payments.gateways.stripe.Refund.create")
    @patch("payments.gateways.stripe.checkout.Session.create")
    def test_a_normal_payment_is_not_refunded_and_keeps_its_payment_details(
        self, create, refund_create
    ):
        self.start(create)

        self.webhook(amount_total=2000)

        order = Order.objects.get()
        self.assertEqual(order.status, Order.Status.PAID)
        self.assertEqual(order.amount_paid, D("20.00"))
        self.assertEqual(order.payment_intent_id, "pi_9")
        refund_create.assert_not_called()

    @patch("payments.gateways.stripe.checkout.Session.create")
    def test_webhook_without_a_payment_intent_still_completes_the_order(self, create):
        self.start(create)
        payload = stripe_event("checkout.session.completed", "cs_test_1", amount_total=2000)
        self.client.post(
            reverse("stripe_webhook"),
            payload,
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE=signed_header(payload),
        )
        order = Order.objects.get()
        self.assertEqual(order.status, Order.Status.PAID)
        self.assertEqual(order.payment_intent_id, "")


@override_settings(**LOCAL)
class LocalModeRefundTests(TestCase):
    """The local gateway takes payment instantly; a failed fulfilment refunds instantly too."""

    def test_payment_recorded_and_refunded_when_stock_vanished(self):
        product = Product.objects.create(name="Tee", price=D("10.00"), stock=1)
        order = Order.objects.create(
            customer=customer_for_user(User.objects.create_user("z", email="z@x.com")),
            status=Order.Status.PENDING,
            payment_session_id="cs_local",
        )
        OrderItem.objects.create(order=order, product=product, quantity=1)
        Product.objects.filter(pk=product.pk).update(stock=0)

        with (
            self.assertLogs("orders.services", level="ERROR"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            complete_payment("cs_local")

        self.assertEqual(Refund.objects.get().amount, D("10.00"))


@override_settings(**LOCAL)
class RefundAdminTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_superuser("boss", "boss@example.com", "x")
        self.order = paid_order()
        self.url = reverse("admin:orders_order_refund", args=[self.order.pk])

    def test_anonymous_and_non_staff_cannot_open_it(self):
        self.assertEqual(self.client.get(self.url).status_code, 302)
        self.client.force_login(User.objects.create_user("shopper"))
        self.assertEqual(self.client.get(self.url).status_code, 302)

    def test_staff_without_change_permission_is_refused(self):
        clerk = User.objects.create_user("clerk", is_staff=True)
        self.client.force_login(clerk)
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_page_shows_what_can_be_refunded(self):
        self.client.force_login(self.staff)
        response = self.client.get(self.url)
        self.assertContains(response, "Still refundable")
        self.assertContains(response, "20.00")

    def test_order_page_links_to_the_refund_page(self):
        self.client.force_login(self.staff)
        response = self.client.get(reverse("admin:orders_order_change", args=[self.order.pk]))
        self.assertContains(response, self.url)

    def test_posting_issues_the_refund_as_the_staff_member(self):
        self.client.force_login(self.staff)

        response = self.client.post(
            self.url, {"amount": "8.00", "reason": "requested_by_customer", "note": "Late"}
        )

        self.assertRedirects(response, reverse("admin:orders_order_change", args=[self.order.pk]))
        refund = Refund.objects.get()
        self.assertEqual(
            (refund.amount, refund.created_by, refund.note), (D("8.00"), self.staff, "Late")
        )

    def test_blank_amount_refunds_everything(self):
        self.client.force_login(self.staff)
        self.client.post(self.url, {"amount": "", "reason": "duplicate"})
        self.assertEqual(Refund.objects.get().amount, D("20.00"))

    def test_too_large_an_amount_shows_the_error_and_refunds_nothing(self):
        self.client.force_login(self.staff)
        response = self.client.post(
            self.url, {"amount": "99.00", "reason": "duplicate"}, follow=False
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Only $20.00")
        self.assertEqual(Refund.objects.count(), 0)

    def test_the_automatic_reason_cannot_be_picked_by_hand(self):
        self.client.force_login(self.staff)
        response = self.client.post(self.url, {"reason": "unfulfilled"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Refund.objects.count(), 0)

    def test_fully_refunded_order_says_so(self):
        issue_refund(self.order.pk)
        self.client.force_login(self.staff)
        self.assertContains(self.client.get(self.url), "nothing left to refund")

    def test_refund_history_is_listed_and_read_only(self):
        issue_refund(self.order.pk, amount=D("5.00"))
        self.client.force_login(self.staff)
        self.assertEqual(
            self.client.get(reverse("admin:payments_refund_changelist")).status_code, 200
        )
        refund = Refund.objects.get()
        detail = self.client.post(reverse("admin:payments_refund_change", args=[refund.pk]), {})
        self.assertEqual(detail.status_code, 403)
        add = self.client.get(reverse("admin:payments_refund_add"))
        self.assertEqual(add.status_code, 403)
        delete = self.client.post(
            reverse("admin:payments_refund_delete", args=[refund.pk]), {"post": "yes"}
        )
        self.assertEqual(delete.status_code, 403)

    def test_order_page_for_an_unpaid_order_has_no_refund_link(self):
        unpaid = Order.objects.create(status=Order.Status.OPEN)
        self.client.force_login(self.staff)
        response = self.client.get(reverse("admin:orders_order_change", args=[unpaid.pk]))
        self.assertNotContains(response, reverse("admin:orders_order_refund", args=[unpaid.pk]))


@override_settings(**LOCAL)
class RefundVisibilityTests(TestCase):
    def setUp(self):
        self.order = paid_order()
        self.user = self.order.customer.user
        self.client.force_login(self.user)

    def test_customer_sees_the_refund_on_their_order(self):
        issue_refund(self.order.pk, amount=D("5.00"))
        response = self.client.get(reverse("order_detail", args=[self.order.pk]))
        self.assertContains(response, "Refunded $5.00")

    def test_failed_refunds_are_not_shown_to_the_customer(self):
        Refund.objects.create(order=self.order, amount=D("5.00"), status=Refund.Status.FAILED)
        response = self.client.get(reverse("order_detail", args=[self.order.pk]))
        self.assertNotContains(response, "Refunded $")

    def test_a_fully_refunded_order_stays_in_the_customers_history(self):
        issue_refund(self.order.pk)
        response = self.client.get(reverse("order_list"))
        self.assertContains(response, "Refunded")


@override_settings(**LOCAL)
class DashboardRefundTests(TestCase):
    def test_partial_refunds_reduce_revenue_and_full_ones_remove_the_order(self):
        partly = paid_order(price="10.00", quantity=2)  # 20.00
        wholly = paid_order(price="10.00", quantity=1, paid="10.00")  # 10.00
        paid_order(price="10.00", quantity=1, paid="10.00")  # 10.00, untouched
        issue_refund(partly.pk, amount=D("5.00"))
        issue_refund(wholly.pk)

        summary = sales_summary(30)

        self.assertEqual(summary.revenue, D("25.00"))  # 15 + 10
        self.assertEqual(summary.orders, 2)
        self.assertEqual(summary.refunded, D("15.00"))
        self.assertEqual(summary.refund_count, 2)

    def test_failed_refunds_are_ignored(self):
        order = paid_order()
        Refund.objects.create(order=order, amount=D("20.00"), status=Refund.Status.FAILED)
        summary = sales_summary(30)
        self.assertEqual(summary.revenue, D("20.00"))
        self.assertEqual(summary.refunded, D("0.00"))

    def test_dashboard_page_shows_the_refund_tile(self):
        staff = User.objects.create_superuser("boss", "b@example.com", "x")
        issue_refund(paid_order().pk, amount=D("5.00"))
        self.client.force_login(staff)
        response = self.client.get(reverse("dashboard"))
        self.assertContains(response, "Refunded (1)")


class GatewayErrorTests(TestCase):
    def test_refund_failed_is_a_plain_exception_with_a_message(self):
        self.assertEqual(str(RefundFailed("nope")), "nope")


def refund_event(
    event_type="refund.created",
    *,
    refund_id="re_dash",
    amount=500,
    status="succeeded",
    payment_intent="pi_1",
    reason=None,
    metadata=None,
):
    return json.dumps(
        {
            "id": "evt_refund",
            "object": "event",
            "type": event_type,
            "data": {
                "object": {
                    "id": refund_id,
                    "object": "refund",
                    "amount": amount,
                    "status": status,
                    "payment_intent": payment_intent,
                    "reason": reason,
                    "metadata": metadata or {},
                }
            },
        }
    ).encode()


@override_settings(**STRIPE)
class DashboardRefundSyncTests(TestCase):
    """Refunds made in the Stripe dashboard reach the order through the webhook."""

    def send(self, payload):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                reverse("stripe_webhook"),
                payload,
                content_type="application/json",
                HTTP_STRIPE_SIGNATURE=signed_header(payload),
            )

    def test_a_partial_dashboard_refund_is_recorded_and_emailed(self):
        order = paid_order()

        response = self.send(refund_event(amount=500, reason="requested_by_customer"))

        self.assertEqual(response.status_code, 200)
        refund = Refund.objects.get()
        self.assertEqual(refund.order, order)
        self.assertEqual(refund.amount, D("5.00"))
        self.assertEqual(refund.status, Refund.Status.SUCCEEDED)
        self.assertEqual(refund.provider_id, "re_dash")
        self.assertEqual(refund.reason, Refund.Reason.REQUESTED)
        self.assertIsNone(refund.created_by)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.PAID)
        self.assertEqual(refundable_amount(order), D("15.00"))
        self.assertEqual(len(mail.outbox), 1)

    def test_a_full_dashboard_refund_marks_the_order_refunded(self):
        order = paid_order()

        self.send(refund_event(amount=2000, reason="fraudulent"))

        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.REFUNDED)

    def test_the_same_event_twice_records_one_refund(self):
        paid_order()
        payload = refund_event()

        self.send(payload)
        self.send(refund_event("refund.updated"))

        self.assertEqual(Refund.objects.count(), 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_unknown_reasons_become_other(self):
        paid_order()
        self.send(refund_event(reason="expired_uncaptured_charge"))
        self.assertEqual(Refund.objects.get().reason, Refund.Reason.OTHER)

    def test_a_pending_refund_waits_for_the_update(self):
        paid_order()

        self.send(refund_event(status="pending"))
        self.assertEqual(Refund.objects.count(), 0)

        self.send(refund_event("refund.updated", status="succeeded"))
        self.assertEqual(Refund.objects.get().status, Refund.Status.SUCCEEDED)

    def test_a_refund_for_an_unknown_payment_is_ignored(self):
        paid_order()
        with self.assertLogs("payments.refunds", level="WARNING"):
            response = self.send(refund_event(payment_intent="pi_other"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Refund.objects.count(), 0)

    @patch("payments.gateways.stripe.Refund.create")
    def test_the_webhook_for_our_own_refund_is_not_counted_twice(self, create):
        create.return_value = stripe_refund("re_ours")
        order = paid_order()
        refund = issue_refund(order.pk, amount=D("5.00"))
        self.assertEqual(create.call_args.kwargs["metadata"]["refund_id"], str(refund.pk))

        self.send(refund_event(refund_id="re_ours", metadata={"refund_id": str(refund.pk)}))

        self.assertEqual(Refund.objects.count(), 1)
        self.assertEqual(refundable_amount(order), D("15.00"))

    @patch("payments.gateways.stripe.Refund.create")
    def test_a_webhook_that_arrives_first_finishes_our_pending_refund_once(self, create):
        order = paid_order()
        pending = Refund.objects.create(order=order, amount=D("20.00"), restocked=True)

        self.send(
            refund_event(refund_id="re_x", amount=2000, metadata={"refund_id": str(pending.pk)})
        )
        # our own request now returns for the same refund
        create.return_value = stripe_refund("re_x")
        send_refund(pending.pk)

        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.REFUNDED)
        self.assertEqual(Product.objects.get().stock, 12)  # stock returned once, not twice
        self.assertEqual(Refund.objects.count(), 1)
        create.assert_not_called()

    def test_dashboard_refunds_reduce_dashboard_revenue(self):
        paid_order(paid="20.00")
        self.send(refund_event(amount=500))
        self.assertEqual(sales_summary().refunded, D("5.00"))
