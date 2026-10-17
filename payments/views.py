import logging
from urllib.parse import urlencode

from django.core import signing
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from orders.models import Order
from orders.services import (
    SHIPPING_FIELDS,
    OrderError,
    TotalMismatch,
    release_order,
    release_order_by_session,
    start_checkout,
)
from orders.views import json_object

from .forms import CheckoutForm
from .gateways import InvalidWebhook, PaymentUnavailable, get_gateway
from .refunds import sync_provider_refund
from .services import attach_payment_session, complete_payment, record_dispute

logger = logging.getLogger(__name__)

CANCEL_TOKEN_SALT = "checkout-cancel"
CANCEL_TOKEN_MAX_AGE = 24 * 60 * 60


@require_POST
def process_order(request):
    payload = json_object(request)
    form_data = payload.get("form") if payload else None
    shipping_data = (payload or {}).get("shipping") or {}
    if not isinstance(form_data, dict) or not isinstance(shipping_data, dict):
        return JsonResponse({"error": "Invalid order data"}, status=400)

    form = CheckoutForm({**shipping_data, **form_data})
    if not form.is_valid():
        return JsonResponse({"error": "Invalid order data"}, status=400)
    data = form.cleaned_data

    # Resolve the gateway first, so a misconfigured server never leaves a pending order behind.
    gateway = get_gateway()
    try:
        order = start_checkout(
            user=request.user,
            guest_cart_raw=request.COOKIES.get("cart", ""),
            total=data["total"],
            name=data["name"],
            email=data["email"],
            shipping={field: data[field] for field in SHIPPING_FIELDS},
            coupon_code=data["coupon"],
        )
    except TotalMismatch as error:
        return JsonResponse({"error": str(error)}, status=409)
    except OrderError as error:
        return JsonResponse({"error": str(error)}, status=400)

    try:
        session = gateway.create_checkout_session(
            order,
            success_url=request.build_absolute_uri(reverse("checkout_success")),
            cancel_url=request.build_absolute_uri(reverse("checkout_cancel"))
            + "?"
            + urlencode({"token": _cancel_token(order)}),
            customer_email=order.customer.email if order.customer else "",
        )
    except PaymentUnavailable:
        logger.exception("Could not start a payment session for order %s", order.pk)
        release_order(order)
        return JsonResponse(
            {"error": "Payment is temporarily unavailable. Please try again."}, status=503
        )

    attach_payment_session(order, session.id)
    if session.paid:
        complete_payment(session.id)

    return JsonResponse({"redirect": session.url})


def checkout_success(request):
    session_id = request.GET.get("session_id", "")
    order = (
        Order.objects.select_related("customer").filter(payment_session_id=session_id).first()
        if session_id
        else None
    )
    if order is None:
        raise Http404

    response = render(request, "payments/checkout_success.html", {"order": order})
    if order.customer is None or order.customer.user_id is None:
        # A guest's cart has been bought, so the browser copy can go.
        response.delete_cookie("cart")
    return response


def checkout_cancel(request):
    """The customer left the payment page. Give their cart back and reopen it."""
    try:
        order_id = signing.loads(
            request.GET.get("token", ""), salt=CANCEL_TOKEN_SALT, max_age=CANCEL_TOKEN_MAX_AGE
        )["order"]
    except signing.BadSignature, KeyError, TypeError:
        raise Http404 from None

    release_order(get_object_or_404(Order, pk=order_id))
    return redirect("cart")


@csrf_exempt
@require_POST
def stripe_webhook(request):
    try:
        event = get_gateway().parse_webhook(
            request.body, request.headers.get("Stripe-Signature", "")
        )
    except InvalidWebhook:
        return HttpResponse(status=400)

    session = event["data"]["object"]
    kind = event["type"]
    paid = kind == "checkout.session.async_payment_succeeded" or (
        kind == "checkout.session.completed" and session["payment_status"] == "paid"
    )
    if paid:
        complete_payment(session["id"], session["amount_total"], _payment_intent(session))
    elif kind in ("checkout.session.expired", "checkout.session.async_payment_failed"):
        release_order_by_session(session["id"])
    elif kind == "charge.dispute.created":
        record_dispute(
            dispute_id=session["id"],
            payment_intent=_payment_intent(session),
            amount_cents=session["amount"],
            reason=_field(session, "reason"),
        )
    elif kind in ("refund.created", "refund.updated", "refund.failed"):
        sync_provider_refund(
            provider_id=session["id"],
            payment_intent=_field(session, "payment_intent"),
            amount_cents=session["amount"],
            status=_field(session, "status"),
            reason=_field(session, "reason"),
            refund_id=_field(_field(session, "metadata", {}), "refund_id"),
        )

    return HttpResponse(status=200)


def _field(obj, name, default=""):
    """Stripe objects have no .get(); a missing or null field gives `default`."""
    try:
        value = obj[name]
    except KeyError, TypeError:
        return default
    return default if value is None else value


def _payment_intent(session) -> str:
    """The PaymentIntent id, which refunds are made against."""
    intent = _field(session, "payment_intent")
    return intent if isinstance(intent, str) else ""


def _cancel_token(order: Order) -> str:
    return signing.dumps({"order": order.pk}, salt=CANCEL_TOKEN_SALT)
