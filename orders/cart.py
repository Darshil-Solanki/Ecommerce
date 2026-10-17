"""Carts: the cookie cart for guests, the OPEN order for accounts."""

import json
import logging
from dataclasses import dataclass
from decimal import Decimal

from django.db import transaction

from accounts.models import Customer
from accounts.services import customer_for_user
from catalog.models import Product
from core.errors import DomainError

from .models import Order, OrderItem

logger = logging.getLogger(__name__)

OPEN = Order.Status.OPEN


class OrderError(DomainError):
    """A cart or checkout action was refused."""


class StockError(OrderError):
    pass


@dataclass(frozen=True)
class GuestLine:
    product: Product
    quantity: int

    @property
    def get_total(self) -> Decimal:
        return self.product.price * self.quantity


@dataclass(frozen=True)
class GuestCart:
    """A cart kept in the browser cookie, priced from the database.

    It exposes the same attributes as Order so templates treat both the same way.
    """

    lines: list[GuestLine]

    @property
    def get_cart_total(self) -> Decimal:
        return sum((line.get_total for line in self.lines), Decimal("0.00"))

    @property
    def get_cart_items(self) -> int:
        return sum(line.quantity for line in self.lines)

    @property
    def shipping(self) -> bool:
        return any(not line.product.digital for line in self.lines)


@dataclass(frozen=True)
class CartView:
    order: Order | GuestCart
    items: list
    cart_items: int


def load_guest_cart(raw_cookie: str) -> GuestCart:
    """Price the guest cart cookie against current products. Invalid entries are skipped."""
    requested = {}
    for key, entry in _parse_cookie(raw_cookie).items():
        product_id, quantity = _to_int(key), _valid_quantity(entry)
        if product_id is not None and quantity is not None:
            requested[product_id] = quantity

    products = Product.objects.in_bulk(list(requested))
    lines = [
        GuestLine(products[product_id], quantity)
        for product_id, quantity in requested.items()
        if product_id in products
    ]
    return GuestCart(lines=lines)


def open_cart(customer: Customer) -> Order:
    order, _ = Order.objects.get_or_create(customer=customer, status=OPEN)
    return order


def cart_for_request(request) -> CartView:
    if request.user.is_authenticated:
        order = open_cart(customer_for_user(request.user))
        return CartView(order=order, items=order.lines, cart_items=order.get_cart_items)

    guest = load_guest_cart(request.COOKIES.get("cart", ""))
    return CartView(order=guest, items=guest.lines, cart_items=guest.get_cart_items)


def change_quantity(user, product: Product, action: str) -> None:
    """Add or remove one unit of `product` from the user's open cart."""
    if action not in ("add", "remove"):
        raise ValueError(f"Unknown cart action: {action}")

    with transaction.atomic():
        order = open_cart(customer_for_user(user))

        if action == "add":
            item, _ = OrderItem.objects.get_or_create(
                order=order, product=product, defaults={"quantity": 0}
            )
            if item.quantity + 1 > product.stock:
                raise StockError(_stock_message(product))
            item.quantity += 1
            item.save(update_fields=["quantity"])
            return

        item = OrderItem.objects.filter(order=order, product=product).first()
        if item is None:
            return
        if item.quantity <= 1:
            item.delete()
        else:
            item.quantity -= 1
            item.save(update_fields=["quantity"])


def merge_guest_cart(user, raw_cookie: str) -> None:
    """Move a guest's cookie cart into the user's open cart. Called when they log in."""
    guest = load_guest_cart(raw_cookie)
    if not guest.lines:
        return

    with transaction.atomic():
        cart = open_cart(customer_for_user(user))
        for line in guest.lines:
            item, _ = OrderItem.objects.get_or_create(
                order=cart, product=line.product, defaults={"quantity": 0}
            )
            item.quantity = min(item.quantity + line.quantity, line.product.stock)
            if item.quantity == 0:
                item.delete()
            else:
                item.save(update_fields=["quantity"])


def _stock_message(product: Product) -> str:
    return f"Only {product.stock} of {product.name} left in stock."


def _parse_cookie(raw_cookie: str) -> dict:
    try:
        cart = json.loads(raw_cookie or "{}")
    except json.JSONDecodeError:
        logger.warning("Malformed cart cookie ignored")
        return {}
    return cart if isinstance(cart, dict) else {}


def _to_int(value) -> int | None:
    try:
        return int(value)
    except TypeError, ValueError:
        return None


def _valid_quantity(entry) -> int | None:
    if not isinstance(entry, dict):
        return None
    quantity = _to_int(entry.get("quantity"))
    if quantity is None or quantity <= 0:
        return None
    return quantity
