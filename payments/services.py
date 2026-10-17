"""Recording what the payment provider tells us."""

import logging
from decimal import Decimal

from django.db import transaction

from core.tasks_util import enqueue
from orders.models import Order
from orders.services import fulfil_order

logger = logging.getLogger(__name__)


def record_dispute(*, dispute_id: str, payment_intent: str, amount_cents: int, reason: str) -> None:
    """A customer disputed a charge with their bank. Money is already being held, and the answer
    has to be sent in the Stripe dashboard before a deadline, so a person must be told: the
    CRITICAL log is mailed to the admin address."""
    order = (
        Order.objects.filter(payment_intent_id=payment_intent).first() if payment_intent else None
    )
    logger.critical(
        "Dispute %s (%s) of %s opened on order %s: answer it in the Stripe dashboard",
        dispute_id,
        reason or "no reason given",
        Decimal(amount_cents) / 100,
        order.pk if order else "unknown",
    )


def attach_payment_session(order: Order, session_id: str) -> None:
    order.payment_session_id = session_id
    order.save(update_fields=["payment_session_id"])


def complete_payment(
    session_id: str, amount_cents: int | None = None, payment_intent: str = ""
) -> Order | None:
    """Mark the order for `session_id` as paid. Safe to call more than once.

    If the customer paid but the order can no longer be fulfilled (stock ran out, or the amount
    is wrong), fulfilment cancels it and the money is refunded automatically.
    """
    from .tasks import refund_unfulfilled_order

    with transaction.atomic():
        order = Order.objects.select_for_update().filter(payment_session_id=session_id).first()
        if order is None:
            logger.warning("Payment for unknown session %s", session_id)
            return None

        owes_refund_if_cancelled = order.status == Order.Status.PENDING or (
            order.status == Order.Status.CANCELLED and order.amount_paid is None
        )
        if payment_intent and not order.payment_intent_id:
            order.payment_intent_id = payment_intent
            order.save(update_fields=["payment_intent_id"])
        order = fulfil_order(order, amount_cents)

        if owes_refund_if_cancelled and order.status == Order.Status.CANCELLED:
            transaction.on_commit(lambda: enqueue(refund_unfulfilled_order, order.pk))
        return order
