"""The dashboard numbers. Revenue is net of refunds."""

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from django.conf import settings
from django.db.models import Count, DecimalField, F, Sum
from django.db.models.functions import TruncDate
from django.utils import timezone

from catalog.models import Product
from orders.models import Coupon, Order, OrderItem
from payments.models import Refund

PAID = Order.Status.PAID
MONEY = DecimalField(max_digits=14, decimal_places=2)
ALLOWED_RANGES = (7, 30, 90)
ZERO = Decimal("0.00")


@dataclass(frozen=True)
class DayPoint:
    day: date
    revenue: Decimal
    orders: int


@dataclass(frozen=True)
class SalesSummary:
    days: int
    series: list[DayPoint]
    revenue: Decimal
    orders: int
    average_order: Decimal | None
    top_products: list[dict]
    status_counts: list[dict]
    low_stock: list[Product]
    coupons: list[Coupon]
    refunded: Decimal
    refund_count: int


def sales_summary(days: int = 30, today: date | None = None) -> SalesSummary:
    """Revenue is the paid orders' items minus their coupon discounts, grouped by payment day."""
    today = today or timezone.localdate()
    first_day = today - timedelta(days=days - 1)
    line_total = F("quantity") * F("product__price")

    paid_items = OrderItem.objects.filter(order__status=PAID, order__paid_at__date__gte=first_day)
    items_by_day = {
        row["day"]: row["total"]
        for row in paid_items.annotate(day=TruncDate("order__paid_at"))
        .values("day")
        .annotate(total=Sum(line_total, output_field=MONEY))
    }
    orders_by_day = {
        row["day"]: row
        for row in Order.objects.filter(status=PAID, paid_at__date__gte=first_day)
        .annotate(day=TruncDate("paid_at"))
        .values("day")
        .annotate(discount=Sum("discount"), orders=Count("id"))
    }

    refunds_by_day = {
        row["day"]: row["total"]
        for row in Refund.objects.filter(
            status=Refund.Status.SUCCEEDED, order__status=PAID, order__paid_at__date__gte=first_day
        )
        .annotate(day=TruncDate("order__paid_at"))
        .values("day")
        .annotate(total=Sum("amount"))
    }

    series = []
    for offset in range(days):
        day = first_day + timedelta(days=offset)
        order_row = orders_by_day.get(day)
        revenue = items_by_day.get(day, ZERO) - (order_row["discount"] if order_row else ZERO)
        revenue -= refunds_by_day.get(day, ZERO)
        series.append(DayPoint(day, revenue, order_row["orders"] if order_row else 0))

    revenue = sum((point.revenue for point in series), ZERO)
    orders = sum(point.orders for point in series)

    refund_stats = Refund.objects.filter(
        status=Refund.Status.SUCCEEDED, created__date__gte=first_day
    ).aggregate(total=Sum("amount"), count=Count("id"))

    return SalesSummary(
        days=days,
        series=series,
        revenue=revenue,
        orders=orders,
        average_order=(revenue / orders).quantize(Decimal("0.01")) if orders else None,
        top_products=list(
            paid_items.values("product__id", "product__name")
            .annotate(units=Sum("quantity"), revenue=Sum(line_total, output_field=MONEY))
            .order_by("-revenue")[:5]
        ),
        status_counts=list(
            Order.objects.exclude(status=Order.Status.OPEN)
            .values("status")
            .annotate(count=Count("id"))
            .order_by("-count")
        ),
        low_stock=list(
            Product.objects.filter(stock__lte=settings.LOW_STOCK_THRESHOLD).order_by("stock")[:10]
        ),
        refunded=refund_stats["total"] or ZERO,
        refund_count=refund_stats["count"],
        coupons=list(Coupon.objects.filter(used_count__gt=0).order_by("-used_count")[:5]),
    )
