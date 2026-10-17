"""Checkout, coupons and order fulfilment.

Views only parse requests and render responses. Money and stock are only ever
changed in the services, inside transactions.
"""

import logging
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from accounts.models import Customer
from accounts.services import customer_for_user
from catalog.models import Product
from catalog.tasks import notify_low_stock
from core.tasks_util import enqueue

from .cart import OPEN, OrderError, StockError, _stock_message, load_guest_cart, open_cart
from .models import Coupon, Order, OrderItem, ShippingAddress
from .tasks import send_order_confirmation

logger = logging.getLogger(__name__)

CENT = Decimal("0.01")
SHIPPING_FIELDS = ("address", "city", "state", "zipcode")
PENDING, PAID, CANCELLED = Order.Status.PENDING, Order.Status.PAID, Order.Status.CANCELLED


class CheckoutError(OrderError):
    pass


class TotalMismatch(OrderError):
    """The total sent by the client differs from the server's total."""


class CouponError(OrderError):
    pass


def orders_for_user(user):
    return (
        Order.objects.filter(customer__user=user)
        .exclude(status=OPEN)
        .select_related("customer")
        .order_by("-date_ordered")
    )


def has_purchased(user, product: Product) -> bool:
    return OrderItem.objects.filter(
        order__customer__user=user, order__status=PAID, product=product
    ).exists()


def start_checkout(
    *,
    user,
    guest_cart_raw: str = "",
    total: Decimal,
    name: str = "",
    email: str = "",
    shipping: dict | None = None,
    coupon_code: str = "",
) -> Order:
    """Freeze the cart as a PENDING order, ready for payment.

    The total (after any coupon) is always recomputed here from the database. `total`
    only detects a stale page. Stock is checked now and deducted only when payment succeeds.
    """
    client_total = total.quantize(CENT)
    shipping = shipping or {}

    if user.is_authenticated:
        return _start_for_user(user, client_total, shipping, coupon_code)
    return _start_for_guest(guest_cart_raw, client_total, name, email, shipping, coupon_code)


def _start_for_user(user, client_total: Decimal, shipping: dict, coupon_code: str) -> Order:
    with transaction.atomic():
        customer = customer_for_user(user)
        if settings.REQUIRE_VERIFIED_EMAIL and not customer.email_verified:
            raise CheckoutError("Please confirm your email address before checking out.")
        # Lock the cart row so its contents cannot change between the check and the save.
        cart = Order.objects.select_for_update().get(pk=open_cart(customer).pk)
        coupon, discount = _check_cart(
            cart, client_total, shipping, coupon_code, user=user, email=customer.email
        )

        cart.status = PENDING
        cart.pending_since = timezone.now()
        cart.coupon, cart.discount = coupon, discount
        cart.save(update_fields=["status", "pending_since", "coupon", "discount"])
        if cart.shipping:
            _save_shipping(cart, customer, shipping)
        return cart


def _start_for_guest(
    raw_cookie: str,
    client_total: Decimal,
    name: str,
    email: str,
    shipping: dict,
    coupon_code: str,
) -> Order:
    if not name:
        raise CheckoutError("A name is required.")
    if not email:
        raise CheckoutError("An email is required.")

    with transaction.atomic():
        guest = load_guest_cart(raw_cookie)
        coupon, discount = _check_cart(guest, client_total, shipping, coupon_code, email=email)

        customer = Customer.objects.create(name=name, email=email)
        order = Order.objects.create(
            customer=customer,
            status=PENDING,
            pending_since=timezone.now(),
            coupon=coupon,
            discount=discount,
        )
        OrderItem.objects.bulk_create(
            [
                OrderItem(order=order, product=line.product, quantity=line.quantity)
                for line in guest.lines
            ]
        )
        if guest.shipping:
            _save_shipping(order, customer, shipping)
        return order


def _check_cart(
    cart, client_total: Decimal, shipping: dict, coupon_code: str = "", *, user=None, email=""
) -> tuple[Coupon | None, Decimal]:
    """Validate the cart for checkout. Returns the coupon applied and its discount."""
    if not cart.lines:
        raise CheckoutError("Your cart is empty.")

    subtotal = cart.get_cart_total.quantize(CENT)
    coupon, discount = None, Decimal("0.00")
    if coupon_code.strip():
        # Lock the coupon row until this checkout commits, so two buyers can't both take the
        # last use: the second one waits, then sees the first one's order counted.
        Coupon.objects.select_for_update().filter(code=coupon_code.strip().upper()).first()
        coupon, discount = quote_coupon(coupon_code, subtotal, user=user, email=email)

    server_total = subtotal - discount
    if client_total != server_total:
        logger.warning("Client total %s does not match server total %s", client_total, server_total)
        raise TotalMismatch("Cart total changed, please reload the page.")

    for line in cart.lines:
        if line.quantity > line.product.stock:
            raise StockError(_stock_message(line.product))

    if cart.shipping and not _has_full_address(shipping):
        raise CheckoutError("Shipping address is incomplete.")

    return coupon, discount


def _claims(coupon: Coupon):
    """Orders that hold a use of the coupon: unpaid checkouts count too, so a use is taken when
    checkout starts. A cancelled or released checkout gives it back."""
    return Order.objects.filter(coupon=coupon, status__in=[PENDING, PAID])


def quote_coupon(
    code: str, subtotal: Decimal, now=None, *, user=None, email=""
) -> tuple[Coupon, Decimal]:
    """Check a coupon against a subtotal. Returns (coupon, discount) or raises CouponError.

    `user` / `email` identify the buyer for the per-customer limit."""
    coupon = Coupon.objects.filter(code=code.strip().upper()).first()
    if coupon is None or not coupon.active:
        raise CouponError("This coupon code is not valid.")

    now = now or timezone.now()
    if coupon.valid_from and now < coupon.valid_from:
        raise CouponError("This coupon is not active yet.")
    if coupon.valid_until and now > coupon.valid_until:
        raise CouponError("This coupon has expired.")
    if coupon.max_uses is not None:
        taken = max(coupon.used_count, _claims(coupon).count())
        if taken >= coupon.max_uses:
            raise CouponError("This coupon has been fully redeemed.")
    if coupon.max_uses_per_customer is not None:
        who = Q(customer__email__iexact=email) if email else Q(pk__in=[])
        if user is not None and user.is_authenticated:
            who |= Q(customer__user=user)
        if _claims(coupon).filter(who).count() >= coupon.max_uses_per_customer:
            raise CouponError("You have already used this coupon.")
    if subtotal < coupon.min_order:
        raise CouponError(f"Spend at least ${coupon.min_order} to use this coupon.")

    discount = coupon.discount_for(subtotal)
    if subtotal - discount < settings.MIN_PAYABLE_TOTAL:
        raise CouponError(f"This coupon can't bring the order below ${settings.MIN_PAYABLE_TOTAL}.")
    return coupon, discount


def _save_shipping(order: Order, customer: Customer, shipping: dict) -> None:
    ShippingAddress.objects.create(
        customer=customer,
        order=order,
        **{field: shipping[field].strip() for field in SHIPPING_FIELDS},
    )


# Fulfilment


def fulfil_order(order: Order, amount_cents: int | None) -> Order:
    if order.status == PAID:
        return order  # webhooks are retried, so this must be a no-op the second time
    if order.status == CANCELLED and order.amount_paid is None:
        # The customer paid a session whose order was already abandoned.
        _record_payment(order, amount_cents)
        logger.error("Order %s was paid after it was cancelled; refunding it", order.pk)
        return order
    if order.status != PENDING:
        logger.critical("Payment received for order %s in state %s", order.pk, order.status)
        return order

    _record_payment(order, amount_cents)

    if amount_cents is not None and amount_cents != _to_cents(order.payable_total):
        logger.error("Payment for order %s does not match its total; refunding it", order.pk)
        _set_status(order, CANCELLED)
        return order

    lines = list(order.lines)
    products = {
        product.pk: product
        for product in Product.objects.select_for_update().filter(
            pk__in=[line.product_id for line in lines]
        )
    }
    short = [line for line in lines if products[line.product_id].stock < line.quantity]
    if short:
        names = ", ".join(products[line.product_id].name for line in short)
        logger.error("Order %s was paid but is out of stock for %s; refunding it", order.pk, names)
        _set_status(order, CANCELLED)
        return order

    for line in lines:
        product = products[line.product_id]
        product.stock -= line.quantity
        product.save(update_fields=["stock"])

    if order.coupon_id:
        _redeem_coupon(order)

    order.paid_at = timezone.now()
    order.status = PAID
    order.save(update_fields=["status", "paid_at"])
    logger.info("Order %s paid", order.pk)

    # Queued only after the transaction commits, so a worker never sees a half-written order.
    transaction.on_commit(lambda: enqueue(send_order_confirmation, order.pk))
    for product in products.values():
        if product.stock <= settings.LOW_STOCK_THRESHOLD:
            transaction.on_commit(lambda pk=product.pk: enqueue(notify_low_stock, pk))
    return order


def _record_payment(order: Order, amount_cents: int | None) -> None:
    """Store what the provider actually took, which is what can be refunded later."""
    paid = order.payable_total if amount_cents is None else Decimal(amount_cents) / 100
    order.amount_paid = paid.quantize(CENT)
    order.save(update_fields=["amount_paid"])


def _redeem_coupon(order: Order) -> None:
    """Count the use. The customer has already paid the discounted price, so a coupon that
    hit its limit in the meantime is honoured and logged rather than refused."""
    coupon = Coupon.objects.select_for_update().get(pk=order.coupon_id)
    if coupon.max_uses is not None and coupon.used_count >= coupon.max_uses:
        logger.warning("Coupon %s went past its limit with order %s", coupon.code, order.pk)
    Coupon.objects.filter(pk=coupon.pk).update(used_count=F("used_count") + 1)


def release_order(order: Order) -> None:
    """Abandon a pending checkout (cancelled or expired) and give the customer their cart back."""
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order.pk)
        if order.status != PENDING:
            return

        customer = order.customer
        if customer is not None and customer.user_id is not None:
            _restore_to_open_cart(order, customer)
        _set_status(order, CANCELLED)


def expire_stale_orders(max_age_hours: int | None = None) -> int:
    """Release checkouts that were started long ago and never finished, so the customer's cart
    comes back even if the provider's "session expired" webhook never arrived. Returns how many.

    Stripe sessions last 24 hours, so the default is a little longer than that."""
    hours = max_age_hours if max_age_hours is not None else settings.PENDING_ORDER_MAX_AGE_HOURS
    cutoff = timezone.now() - timedelta(hours=hours)
    stale = Order.objects.filter(status=PENDING).filter(
        Q(pending_since__lt=cutoff) | Q(pending_since__isnull=True, date_ordered__lt=cutoff)
    )
    for order in stale:
        release_order(order)
    return len(stale)


def release_order_by_session(session_id: str) -> None:
    order = Order.objects.filter(payment_session_id=session_id).first()
    if order is not None:
        release_order(order)


def _restore_to_open_cart(order: Order, customer: Customer) -> None:
    cart = open_cart(customer)
    for line in order.lines:
        item, _ = OrderItem.objects.get_or_create(
            order=cart, product=line.product, defaults={"quantity": 0}
        )
        item.quantity += line.quantity
        item.save(update_fields=["quantity"])


def _set_status(order: Order, status: str) -> None:
    order.status = status
    order.save(update_fields=["status"])


def _to_cents(amount: Decimal) -> int:
    return int((amount * 100).to_integral_value())


def _has_full_address(shipping: dict) -> bool:
    return all(str(shipping.get(field, "")).strip() for field in SHIPPING_FIELDS)
