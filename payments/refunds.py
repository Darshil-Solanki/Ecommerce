"""Refunds: how much can still be returned, issuing one, and finishing the books afterwards."""

import logging
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import F, Sum
from django.utils import timezone

from catalog.models import Product
from core.errors import DomainError
from core.tasks_util import enqueue
from orders.models import Order

from .gateways import RefundFailed, get_gateway
from .models import Refund

logger = logging.getLogger(__name__)

ZERO = Decimal("0.00")
# A refund the provider has not confirmed yet still counts against the order, so it can't be
# refunded twice while the first attempt is in flight.
COUNTED = (Refund.Status.PENDING, Refund.Status.SUCCEEDED)


class RefundError(DomainError):
    pass


def refunded_total(order: Order) -> Decimal:
    return order.refunds.filter(status__in=COUNTED).aggregate(total=Sum("amount"))["total"] or ZERO


def refundable_amount(order: Order) -> Decimal:
    """What can still be returned: what was actually paid, minus refunds already made."""
    if order.amount_paid is None:
        return ZERO
    return max(order.amount_paid - refunded_total(order), ZERO)


def issue_refund(
    order_id: int,
    *,
    amount: Decimal | None = None,
    reason: str = Refund.Reason.REQUESTED,
    note: str = "",
    restock: bool = False,
    by=None,
) -> Refund:
    """Refund `amount` (default: everything still refundable) of an order's payment.

    The refund row is saved first, inside a lock on the order, so two staff members clicking at
    once cannot refund more than was paid. The provider is called after that transaction commits.
    """
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order_id)
        remaining = refundable_amount(order)
        if remaining <= 0:
            raise RefundError("There is nothing left to refund on this order.")

        amount = remaining if amount is None else Decimal(amount).quantize(Decimal("0.01"))
        if amount <= 0:
            raise RefundError("The refund amount must be more than zero.")
        if amount > remaining:
            raise RefundError(f"Only ${remaining} can still be refunded on this order.")
        if restock and amount != remaining:
            raise RefundError("Stock can only be returned when the whole order is refunded.")
        if restock and order.status != Order.Status.PAID:
            raise RefundError("Only a paid order has stock to return.")

        refund = Refund.objects.create(
            order=order, amount=amount, reason=reason, note=note, restocked=restock, created_by=by
        )
    return send_refund(refund.pk)


def send_refund(refund_id: int) -> Refund:
    """Ask the provider to pay the refund out. Safe to repeat: the provider sees the same
    idempotency key, so a retry after a timeout cannot pay twice."""
    refund = Refund.objects.select_related("order").get(pk=refund_id)
    if refund.status != Refund.Status.PENDING:
        return refund

    try:
        result = get_gateway().refund(
            refund.order,
            refund.amount,
            reason=refund.reason,
            idempotency_key=f"refund-{refund.pk}",
            refund_id=refund.pk,
        )
    except RefundFailed as error:
        refund.status, refund.error = Refund.Status.FAILED, str(error)[:500]
        refund.save(update_fields=["status", "error"])
        logger.critical("Refund %s for order %s failed: %s", refund.pk, refund.order_id, error)
        raise RefundError("The payment provider could not process the refund.") from error

    _finish(refund, result.id)
    return refund


def _finish(refund: Refund, provider_id: str) -> None:
    from .tasks import send_refund_notice

    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=refund.order_id)
        # The provider's webhook and our own request can both report the same refund.
        refund.refresh_from_db()
        if refund.status == Refund.Status.SUCCEEDED:
            return
        refund.status, refund.provider_id = Refund.Status.SUCCEEDED, provider_id
        refund.save(update_fields=["status", "provider_id"])

        if refund.restocked:
            _return_stock(order)
        if order.status == Order.Status.PAID and refundable_amount(order) == 0:
            order.status = Order.Status.REFUNDED
            order.save(update_fields=["status"])
        transaction.on_commit(lambda: enqueue(send_refund_notice, refund.pk))
    logger.info("Refunded %s on order %s", refund.amount, refund.order_id)


def _return_stock(order: Order) -> None:
    for line in order.lines:
        Product.objects.filter(pk=line.product_id).update(stock=F("stock") + line.quantity)


def retry_stuck_refunds(older_than_minutes: int = 10) -> int:
    """Re-send refunds left pending, for example after the worker died between saving a refund
    and hearing back. Returns how many were retried."""
    cutoff = timezone.now() - timedelta(minutes=older_than_minutes)
    stuck = Refund.objects.filter(status=Refund.Status.PENDING, created__lt=cutoff)
    done = 0
    for refund in stuck:
        try:
            send_refund(refund.pk)
            done += 1
        except RefundError:
            pass  # already logged as CRITICAL
    return done


def sync_provider_refund(
    *,
    provider_id: str,
    payment_intent: str,
    amount_cents: int,
    status: str,
    reason: str = "",
    refund_id: str = "",
) -> Refund | None:
    """Record a refund the provider reports. Handles two cases:

    * one we asked for (matched by our id in the refund's metadata, or by the provider id):
      the webhook may arrive before our own request returns, so this finishes it;
    * one made elsewhere, such as in the Stripe dashboard: a new `Refund` row is added so the
      order, revenue and customer email stay right.

    Safe to call repeatedly with the same refund.
    """
    existing = None
    if refund_id.isdigit():
        existing = Refund.objects.filter(pk=int(refund_id)).first()
    if existing is None and provider_id:
        existing = Refund.objects.filter(provider_id=provider_id).first()

    if existing is not None:
        if existing.status == Refund.Status.PENDING:
            if status == "succeeded":
                _finish(existing, provider_id)
            elif status in ("failed", "canceled"):
                existing.status, existing.provider_id = Refund.Status.FAILED, provider_id
                existing.error = f"Stripe reported the refund as {status}."
                existing.save(update_fields=["status", "provider_id", "error"])
                logger.critical(
                    "Refund %s for order %s %s at Stripe", existing.pk, existing.order_id, status
                )
        return existing
    if status != "succeeded":
        return None  # a pending refund is reported again once it settles

    order = (
        Order.objects.filter(payment_intent_id=payment_intent).first() if payment_intent else None
    )
    if order is None:
        logger.warning("Refund %s is for an unknown payment %s", provider_id, payment_intent)
        return None

    amount = (Decimal(amount_cents) / 100).quantize(Decimal("0.01"))
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order.pk)
        if amount > refundable_amount(order):
            logger.error(
                "Refund %s of %s on order %s is more than was left to refund",
                provider_id,
                amount,
                order.pk,
            )
        refund = Refund.objects.create(
            order=order,
            amount=amount,
            reason=reason if reason in Refund.Reason.values else Refund.Reason.OTHER,
            note="Issued outside this site (for example in the Stripe dashboard).",
            provider_id=provider_id,
        )
        _finish(refund, provider_id)
    return refund
