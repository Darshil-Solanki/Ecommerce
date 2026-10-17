from decimal import Decimal

from django.conf import settings
from django.db import models

from orders.models import Order


class Refund(models.Model):
    """Money returned to the customer. One row per attempt, so the history is never rewritten."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        SUCCEEDED = "succeeded", "Refunded"
        FAILED = "failed", "Failed"

    class Reason(models.TextChoices):
        REQUESTED = "requested_by_customer", "Customer request"
        DUPLICATE = "duplicate", "Duplicate payment"
        FRAUDULENT = "fraudulent", "Fraudulent"
        UNFULFILLED = "unfulfilled", "Could not be fulfilled after payment"
        OTHER = "other", "Other"

    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name="refunds")
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    reason = models.CharField(max_length=30, choices=Reason.choices, default=Reason.REQUESTED)
    note = models.CharField(max_length=300, blank=True, default="")
    restocked = models.BooleanField(default=False)
    provider_id = models.CharField(max_length=255, blank=True, default="")
    error = models.CharField(max_length=500, blank=True, default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(amount__gt=Decimal("0")), name="refund_amount_positive"
            ),
        ]

    def __str__(self) -> str:
        return f"Refund {self.pk}: {self.amount} for order {self.order_id} ({self.status})"
