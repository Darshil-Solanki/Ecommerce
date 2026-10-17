"""Payment providers. Views talk to `get_gateway()`; only this module knows about Stripe."""

import uuid
from dataclasses import dataclass
from decimal import Decimal

import stripe
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured


class PaymentUnavailable(Exception):
    """The payment provider could not start a checkout session."""


class InvalidWebhook(Exception):
    """A webhook failed signature verification or could not be parsed."""


@dataclass(frozen=True)
class CheckoutSession:
    id: str
    url: str
    paid: bool  # True when the provider has already taken payment (dev only)


class RefundFailed(Exception):
    """The provider refused or could not process a refund."""


@dataclass(frozen=True)
class RefundResult:
    id: str
    status: str  # "succeeded" or "pending": the money is on its way either way


STRIPE_REFUND_REASONS = {"duplicate", "fraudulent", "requested_by_customer"}


class StripeGateway:
    def __init__(self, api_key: str, currency: str, webhook_secret: str):
        self.api_key = api_key
        self.currency = currency
        self.webhook_secret = webhook_secret

    def create_checkout_session(self, order, *, success_url, cancel_url, customer_email=""):
        line_items = [
            {
                "quantity": line.quantity,
                "price_data": {
                    "currency": self.currency,
                    "unit_amount": int(line.product.price * 100),
                    "product_data": {"name": line.product.name},
                },
            }
            for line in order.lines
        ]
        try:
            discounts = self._discounts(order)
            session = stripe.checkout.Session.create(
                api_key=self.api_key,
                mode="payment",
                line_items=line_items,
                discounts=discounts or None,
                success_url=success_url + "?session_id={CHECKOUT_SESSION_ID}",
                cancel_url=cancel_url,
                customer_email=customer_email or None,
                client_reference_id=str(order.pk),
                metadata={"order_id": str(order.pk)},
            )
        except stripe.StripeError as error:
            raise PaymentUnavailable(str(error)) from error
        return CheckoutSession(id=session.id, url=session.url, paid=False)

    def _discounts(self, order) -> list[dict]:
        """Stripe line items cannot be negative, so a coupon becomes a one-use Stripe coupon."""
        if order.discount <= 0:
            return []
        coupon = stripe.Coupon.create(
            api_key=self.api_key,
            amount_off=int(order.discount * 100),
            currency=self.currency,
            duration="once",
            max_redemptions=1,
            name=order.coupon.code if order.coupon else "Discount",
        )
        return [{"coupon": coupon.id}]

    def refund(
        self, order, amount: Decimal, *, reason: str, idempotency_key: str, refund_id: int = 0
    ) -> RefundResult:
        """Refund part or all of an order's payment. The idempotency key makes a retry after a
        timeout return the same refund instead of paying out twice."""
        try:
            payment_intent = (
                order.payment_intent_id
                or stripe.checkout.Session.retrieve(
                    order.payment_session_id, api_key=self.api_key
                ).payment_intent
            )
            if not payment_intent:
                raise RefundFailed("The order has no payment to refund.")
            refund = stripe.Refund.create(
                api_key=self.api_key,
                payment_intent=payment_intent,
                amount=int((amount * 100).to_integral_value()),
                reason=reason if reason in STRIPE_REFUND_REASONS else None,
                metadata={"order_id": str(order.pk), "refund_id": str(refund_id)},
                idempotency_key=idempotency_key,
            )
        except stripe.StripeError as error:
            raise RefundFailed(str(error)) from error
        if refund.status in ("failed", "canceled"):
            raise RefundFailed(f"Stripe reported the refund as {refund.status}.")
        return RefundResult(id=refund.id, status=refund.status)

    def parse_webhook(self, payload: bytes, signature: str):
        if not self.webhook_secret:
            raise InvalidWebhook("STRIPE_WEBHOOK_SECRET is not set")
        try:
            return stripe.Webhook.construct_event(payload, signature, self.webhook_secret)
        except (ValueError, stripe.SignatureVerificationError) as error:
            raise InvalidWebhook(str(error)) from error


class LocalGateway:
    """Development stand-in used only when DEBUG is on and no Stripe key is configured.

    It takes payment instantly, so the full checkout flow can be tried without an account.
    """

    def create_checkout_session(self, order, *, success_url, cancel_url, customer_email=""):
        session_id = f"local_{uuid.uuid4().hex}"
        return CheckoutSession(
            id=session_id, url=f"{success_url}?session_id={session_id}", paid=True
        )

    def refund(
        self, order, amount: Decimal, *, reason: str, idempotency_key: str, refund_id: int = 0
    ) -> RefundResult:
        return RefundResult(id=f"local_re_{uuid.uuid4().hex}", status="succeeded")

    def parse_webhook(self, payload: bytes, signature: str):
        raise InvalidWebhook("Webhooks are not used in local mode")


def get_gateway():
    if settings.STRIPE_SECRET_KEY:
        return StripeGateway(
            api_key=settings.STRIPE_SECRET_KEY,
            currency=settings.STRIPE_CURRENCY,
            webhook_secret=settings.STRIPE_WEBHOOK_SECRET,
        )
    if settings.DEBUG:
        return LocalGateway()
    raise ImproperlyConfigured("STRIPE_SECRET_KEY must be set when DJANGO_DEBUG is off.")
