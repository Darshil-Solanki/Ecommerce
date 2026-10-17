"""Background jobs about the catalog."""

import logging

from celery import shared_task
from django.conf import settings
from django.core.mail import send_mail

from .models import Product

logger = logging.getLogger(__name__)


@shared_task(autoretry_for=(Exception,), retry_backoff=True, max_retries=3)
def notify_low_stock(product_id: int) -> None:
    product = Product.objects.filter(pk=product_id).first()
    if product is None or product.stock > settings.LOW_STOCK_THRESHOLD:
        return

    logger.warning("Low stock: %s has %s left", product.name, product.stock)
    if settings.ADMIN_EMAIL:
        send_mail(
            subject=f"Low stock: {product.name}",
            message=f"{product.name} has {product.stock} left.",
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[settings.ADMIN_EMAIL],
        )
