from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse

from orders.admin import OrderAdmin
from orders.models import Order

from .forms import RefundForm
from .models import Refund
from .refunds import RefundError, issue_refund, refundable_amount


class RefundInline(admin.TabularInline):
    model = Refund
    extra = 0
    can_delete = False
    fields = ("created", "amount", "status", "reason", "note", "restocked", "created_by", "error")
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(Refund)
class RefundAdmin(admin.ModelAdmin):
    list_display = ("pk", "order", "amount", "status", "reason", "created_by", "created")
    list_filter = ("status", "reason")
    search_fields = ("order__customer__email", "provider_id")

    # Refunds are history and money has moved: they are made through the refund page only.
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class OrderWithRefundsAdmin(OrderAdmin):
    """The orders admin from the orders app, plus refund history and a refund page."""

    inlines = [*OrderAdmin.inlines, RefundInline]

    def get_urls(self):
        refund_view = self.admin_site.admin_view(self.refund_view)
        return [
            path("<int:order_id>/refund/", refund_view, name="orders_order_refund"),
            *super().get_urls(),
        ]

    def refund_view(self, request, order_id):
        order = get_object_or_404(Order, pk=order_id)
        if not self.has_change_permission(request, order):
            raise PermissionDenied

        remaining = refundable_amount(order)
        form = RefundForm(request.POST or None, initial={"reason": Refund.Reason.REQUESTED})
        if request.method == "POST" and form.is_valid():
            try:
                refund = issue_refund(
                    order.pk,
                    amount=form.cleaned_data["amount"],
                    reason=form.cleaned_data["reason"],
                    note=form.cleaned_data["note"],
                    restock=form.cleaned_data["restock"],
                    by=request.user,
                )
            except RefundError as error:
                messages.error(request, str(error))
            else:
                messages.success(request, f"Refunded ${refund.amount}.")
                return redirect(reverse("admin:orders_order_change", args=[order.pk]))

        context = {
            **self.admin_site.each_context(request),
            "title": f"Refund order #{order.pk}",
            "order": order,
            "remaining": remaining,
            "form": form,
            "opts": self.model._meta,
        }
        return TemplateResponse(request, "admin/payments/refund_form.html", context)


admin.site.unregister(Order)
admin.site.register(Order, OrderWithRefundsAdmin)
