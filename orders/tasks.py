"""Background jobs about orders. Run by a Celery worker, or inline when no broker is configured."""

import logging

from celery import shared_task
from django.conf import settings
from django.core.mail import send_mail

from .models import Order

logger = logging.getLogger(__name__)


@shared_task(autoretry_for=(Exception,), retry_backoff=True, max_retries=3)
def send_order_confirmation(order_id: int) -> None:
    order = Order.objects.select_related("customer").get(pk=order_id)
    if order.status != Order.Status.PAID or not order.customer or not order.customer.email:
        return

    lines = "\n".join(
        f"  {line.quantity} x {line.product.name}  ${line.get_total}" for line in order.lines
    )
    discount = f"Discount ({order.coupon.code}): -${order.discount}\n" if order.discount else ""
    send_mail(
        subject=f"Order #{order.pk} confirmed",
        message=(
            f"Hi {order.customer.name or 'there'},\n\n"
            f"Thanks for your order. We received your payment.\n\n"
            f"{lines}\n\n{discount}Total: ${order.payable_total}\n"
        ),
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=[order.customer.email],
    )
    logger.info("Confirmation email sent for order %s", order.pk)


@shared_task
def expire_stale_orders() -> int:
    from .services import expire_stale_orders as expire

    return expire()
