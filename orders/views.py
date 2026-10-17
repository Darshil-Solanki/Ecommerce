import json

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from catalog.models import Product

from .cart import OrderError, cart_for_request, change_quantity
from .models import Order
from .services import CouponError, orders_for_user, quote_coupon, release_order


def cart(request):
    return _render_cart_page(request, "orders/cart.html")


def checkout(request):
    return _render_cart_page(request, "orders/checkout.html")


def _render_cart_page(request, template):
    cart = cart_for_request(request)
    context = {"items": cart.items, "order": cart.order}
    if request.user.is_authenticated:
        # A checkout the customer started and left: their items are held in it.
        context["pending_order"] = orders_for_user(request.user).filter(status="pending").first()
    return render(request, template, context)


@require_POST
def update_item(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Login required"}, status=401)

    payload = json_object(request)
    if payload is None:
        return JsonResponse({"error": "Invalid request"}, status=400)

    try:
        product_id = int(payload["product_id"])
        action = payload["action"]
    except KeyError, TypeError, ValueError:
        return JsonResponse({"error": "Invalid request"}, status=400)

    if action not in ("add", "remove"):
        return JsonResponse({"error": "Unknown action"}, status=400)

    product = Product.objects.filter(pk=product_id).first()
    if product is None:
        return JsonResponse({"error": "Product not found"}, status=404)

    try:
        change_quantity(request.user, product, action)
    except OrderError as error:
        return JsonResponse({"error": str(error)}, status=400)

    return JsonResponse("Item Updated", safe=False)


@require_POST
def coupon_quote(request):
    """Preview a coupon against the current cart, so the checkout page can show the new total."""
    payload = json_object(request)
    code = str((payload or {}).get("code", "")).strip()
    if not code:
        return JsonResponse({"error": "Enter a coupon code."}, status=400)

    subtotal = cart_for_request(request).order.get_cart_total
    try:
        customer = getattr(request.user, "customer", None)
        coupon, discount = quote_coupon(
            code, subtotal, user=request.user, email=customer.email if customer else ""
        )
    except CouponError as error:
        return JsonResponse({"error": str(error)}, status=400)
    return JsonResponse(
        {
            "code": coupon.code,
            "discount": str(discount),
            "total": str(subtotal - discount),
        }
    )


@login_required
def order_list(request):
    return render(request, "orders/orders.html", {"orders": orders_for_user(request.user)})


@login_required
def order_detail(request, pk):
    order = get_object_or_404(orders_for_user(request.user), pk=pk)
    return render(request, "orders/order_detail.html", {"order": order})


@login_required
@require_POST
def cancel_order(request, pk):
    """Give up a checkout that has not been paid and get the items back in the cart."""
    order = get_object_or_404(orders_for_user(request.user), pk=pk)
    if order.status == Order.Status.PENDING:
        release_order(order)
        messages.success(
            request, "Your checkout was cancelled and the items are back in your cart."
        )
    else:
        messages.error(request, "Only an order that is still awaiting payment can be cancelled.")
    return redirect("cart")


def json_object(request):
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None
