from django.contrib import admin

from .models import Coupon, Order, OrderItem, ShippingAddress


class OrderItemInline(admin.TabularInline):
    model = OrderItem
    extra = 0
    readonly_fields = ("product", "quantity")
    can_delete = False


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    list_display = ("pk", "customer", "status", "discount", "paid_at", "date_ordered")
    list_filter = ("status",)
    search_fields = ("customer__email", "payment_session_id")
    # Money, status and payment ids change only through the services (fulfilment, refunds), so a
    # hand edit cannot skip the stock update or change what can be refunded.
    readonly_fields = (
        "customer",
        "status",
        "payment_session_id",
        "payment_intent_id",
        "amount_paid",
        "date_ordered",
        "paid_at",
        "pending_since",
        "coupon",
        "discount",
    )
    inlines = [OrderItemInline]


@admin.register(Coupon)
class CouponAdmin(admin.ModelAdmin):
    list_display = (
        "code",
        "kind",
        "value",
        "min_order",
        "used_count",
        "max_uses",
        "max_uses_per_customer",
        "active",
    )
    list_filter = ("active", "kind")
    search_fields = ("code",)
    readonly_fields = ("used_count",)


admin.site.register([OrderItem, ShippingAddress])
