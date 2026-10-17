"""Catalog queries and reviews."""

from django.conf import settings
from django.db.models import Avg, Count, Q

from accounts.services import is_email_verified
from core.errors import DomainError

from .models import Product, Review


class ReviewError(DomainError):
    pass


def catalog_products():
    """Products with their average rating and review count, in one query."""
    return Product.objects.annotate(
        avg_rating=Avg("reviews__rating"), review_count=Count("reviews")
    ).order_by("name")


def search_products(query: str = ""):
    products = catalog_products()
    if query:
        products = products.filter(Q(name__icontains=query) | Q(description__icontains=query))
    return products


def can_review(user, product: Product) -> bool:
    """Only customers with a paid order containing the product can review it."""
    # Imported here because orders depends on catalog (an order line points at a product),
    # so the reverse import must not happen when the modules load.
    from orders.services import has_purchased

    return user.is_authenticated and has_purchased(user, product)


def submit_review(user, product: Product, rating: int, comment: str = "") -> Review:
    """Create the user's review of a product, or replace their earlier one."""
    if not can_review(user, product):
        raise ReviewError("Only customers who bought this product can review it.")
    if settings.REQUIRE_VERIFIED_EMAIL and not is_email_verified(user):
        raise ReviewError("Please confirm your email address before writing a review.")
    review, _ = Review.objects.update_or_create(
        product=product, user=user, defaults={"rating": rating, "comment": comment}
    )
    return review
