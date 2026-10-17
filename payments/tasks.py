import logging

from celery import shared_task
from django.conf import settings
from django.core.mail import send_mail

from orders.models import Order

from .models import Refund
from .refunds import RefundError, issue_refund, retry_stuck_refunds

logger = logging.getLogger(__name__)


@shared_task(autoretry_for=(Exception,), retry_backoff=True, max_retries=3)
def send_refund_notice(refund_id: int) -> None:
    refund = Refund.objects.select_related("order__customer").filter(pk=refund_id).first()
    customer = refund.order.customer if refund else None
    if refund is None or refund.status != Refund.Status.SUCCEEDED or not customer:
        return
    if not customer.email:
        return

    send_mail(
        subject=f"Refund for order #{refund.order_id}",
        message=(
            f"Hi {customer.name or 'there'},\n\n"
            f"We refunded ${refund.amount} for order #{refund.order_id}. "
            f"It can take a few days to show on your statement.\n"
        ),
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=[customer.email],
    )


@shared_task(autoretry_for=(Exception,), retry_backoff=True, max_retries=3)
def refund_unfulfilled_order(order_id: int) -> None:
    """A customer paid for an order we could not fulfil (stock ran out, or the amount did not
    match). Pay the money back without waiting for a person."""
    order = Order.objects.filter(pk=order_id).first()
    if order is None:
        return
    try:
        issue_refund(
            order_id,
            reason=Refund.Reason.UNFULFILLED,
            note="Automatic refund: the order could not be fulfilled after payment.",
        )
    except RefundError as error:
        # Already refunded, or the provider said no (which was logged at CRITICAL).
        logger.error("Automatic refund for order %s did not go through: %s", order_id, error)


@shared_task
def retry_pending_refunds() -> int:
    return retry_stuck_refunds()
