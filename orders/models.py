from decimal import ROUND_HALF_UP, Decimal
from functools import cached_property

from django.db import models

from accounts.models import Customer
from catalog.models import Product


class Coupon(models.Model):
    """A discount code. Rules are checked by services.quote_coupon."""

    class Kind(models.TextChoices):
        PERCENT = "percent", "Percent off"
        FIXED = "fixed", "Fixed amount off"

    code = models.CharField(max_length=40, unique=True)
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.PERCENT)
    value = models.DecimalField(max_digits=8, decimal_places=2)
    min_order = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    max_uses = models.PositiveIntegerField(null=True, blank=True, help_text="Blank = unlimited")
    max_uses_per_customer = models.PositiveIntegerField(
        null=True, blank=True, help_text="Blank = unlimited. Counted by account or email address."
    )
    used_count = models.PositiveIntegerField(default=0, editable=False)
    valid_from = models.DateTimeField(null=True, blank=True)
    valid_until = models.DateTimeField(null=True, blank=True)
    active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(value__gt=0), name="coupon_value_positive"),
            models.CheckConstraint(
                condition=models.Q(kind="fixed") | models.Q(value__lte=100),
                name="coupon_percent_at_most_100",
            ),
        ]

    def __str__(self) -> str:
        return self.code

    def save(self, *args, **kwargs):
        self.code = self.code.strip().upper()
        super().save(*args, **kwargs)

    def discount_for(self, subtotal: Decimal) -> Decimal:
        """Amount taken off `subtotal`, rounded to cents and never more than the subtotal."""
        if self.kind == self.Kind.PERCENT:
            amount = subtotal * self.value / 100
        else:
            amount = self.value
        return min(amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), subtotal)


class Order(models.Model):
    """A cart while OPEN. Once checkout starts it is PENDING, then PAID or CANCELLED.

    A paid order that is fully refunded becomes REFUNDED. `amount_paid` is what the provider
    actually took, which is what refunds are limited by."""

    class Status(models.TextChoices):
        OPEN = "open", "Open cart"
        PENDING = "pending", "Awaiting payment"
        PAID = "paid", "Paid"
        CANCELLED = "cancelled", "Cancelled"
        REFUNDED = "refunded", "Refunded"

    customer = models.ForeignKey(Customer, on_delete=models.SET_NULL, null=True, blank=True)
    date_ordered = models.DateTimeField(auto_now_add=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.OPEN)
    payment_session_id = models.CharField(max_length=255, blank=True, default="")
    paid_at = models.DateTimeField(null=True, blank=True)
    pending_since = models.DateTimeField(null=True, blank=True, help_text="When checkout started")
    payment_intent_id = models.CharField(max_length=255, blank=True, default="")
    amount_paid = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    coupon = models.ForeignKey(Coupon, null=True, blank=True, on_delete=models.PROTECT)
    discount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))

    class Meta:
        constraints = [
            # A customer has at most one open cart.
            models.UniqueConstraint(
                fields=["customer"],
                condition=models.Q(status="open"),
                name="one_open_order_per_customer",
            ),
            models.CheckConstraint(
                condition=models.Q(discount__gte=0), name="order_discount_not_negative"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.pk}"

    @cached_property
    def lines(self) -> list[OrderItem]:
        """All items with their products, loaded in one query per order instance."""
        return list(self.orderitem_set.select_related("product"))

    @property
    def shipping(self) -> bool:
        return any(not line.product.digital for line in self.lines)

    @property
    def get_cart_total(self) -> Decimal:
        return sum((line.get_total for line in self.lines), Decimal("0.00"))

    @property
    def payable_total(self) -> Decimal:
        """What the customer pays: the items minus the coupon discount."""
        return self.get_cart_total - self.discount

    @property
    def get_cart_items(self) -> int:
        return sum(line.quantity for line in self.lines)


class OrderItem(models.Model):
    product = models.ForeignKey(Product, on_delete=models.PROTECT)
    order = models.ForeignKey(Order, on_delete=models.CASCADE)
    quantity = models.PositiveIntegerField(default=0)
    date_added = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["order", "product"], name="unique_product_per_order"),
        ]

    def __str__(self) -> str:
        return f"{self.quantity} x {self.product_id}"

    @property
    def get_total(self) -> Decimal:
        return self.product.price * self.quantity


class ShippingAddress(models.Model):
    customer = models.ForeignKey(Customer, on_delete=models.SET_NULL, null=True)
    order = models.ForeignKey(Order, on_delete=models.SET_NULL, null=True)
    address = models.CharField(max_length=200)
    city = models.CharField(max_length=100)
    state = models.CharField(max_length=100)
    zipcode = models.CharField(max_length=10)
    date_added = models.DateTimeField(auto_now_add=True)

    def __str__(self) -> str:
        return self.address
