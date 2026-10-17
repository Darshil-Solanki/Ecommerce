"""Customers and email verification."""

import logging

from django.conf import settings
from django.core import signing
from django.utils import timezone

from core.errors import DomainError
from core.tasks_util import enqueue

from .models import Customer

logger = logging.getLogger(__name__)

VERIFY_SALT = "email-verification"


class VerificationError(DomainError):
    pass


def customer_for_user(user) -> Customer:
    customer, _ = Customer.objects.get_or_create(
        user=user,
        defaults={"name": user.get_full_name() or user.get_username(), "email": user.email},
    )
    if user.email and customer.email != user.email:
        # The account's address changed (for example in the admin). Mail must follow it, and the
        # new address has not been proven yet.
        customer.email, customer.email_verified_at = user.email, None
        customer.save(update_fields=["email", "email_verified_at"])
    return customer


def is_email_verified(user) -> bool:
    return user.is_authenticated and customer_for_user(user).email_verified


def verification_token(user) -> str:
    """Signed, expiring, and tied to the address it was sent to: changing the email kills it."""
    return signing.dumps({"user": user.pk, "email": user.email}, salt=VERIFY_SALT)


def verification_url(user) -> str:
    from django.urls import reverse

    path = reverse("verify_email", args=[verification_token(user)])
    return settings.SITE_URL.rstrip("/") + path


def send_verification(user) -> None:
    from .tasks import send_verification_email

    if user.email:
        enqueue(send_verification_email, user.pk)


def verify_email(token: str):
    """Mark the address in `token` as verified. Returns the user, or raises VerificationError."""
    from django.contrib.auth import get_user_model

    try:
        data = signing.loads(token, salt=VERIFY_SALT, max_age=settings.EMAIL_VERIFICATION_MAX_AGE)
    except signing.SignatureExpired:
        raise VerificationError("This verification link has expired. Request a new one.") from None
    except signing.BadSignature:
        raise VerificationError("This verification link is not valid.") from None

    user = get_user_model().objects.filter(pk=data.get("user")).first()
    if user is None or user.email != data.get("email"):
        raise VerificationError("This verification link is no longer valid.")

    mark_verified(user)
    return user


def mark_verified(user) -> None:
    customer = customer_for_user(user)
    if customer.email_verified_at is None:
        customer.email_verified_at = timezone.now()
        customer.save(update_fields=["email_verified_at"])
        logger.info("Email verified for user %s", user.pk)
    _adopt_guest_orders(customer)


def _adopt_guest_orders(customer: Customer) -> None:
    """Move orders placed as a guest with this (now verified) address onto the account.

    Only after verification: before that, anyone could register with someone else's address
    and read their order history. Uses the reverse relations, so accounts need not import orders.
    """
    guests = Customer.objects.filter(user__isnull=True, email__iexact=customer.email)
    for guest in guests:
        guest.order_set.update(customer=customer)
        guest.shippingaddress_set.update(customer=customer)
        if not guest.order_set.exists() and not guest.shippingaddress_set.exists():
            guest.delete()


def update_profile(user, *, name: str, avatar=None, remove_avatar: bool = False) -> Customer:
    """Change the display name and/or picture. `avatar` is an already-cleaned image file.
    The replaced picture is deleted from storage so old files don't pile up."""
    customer = customer_for_user(user)
    customer.name = name
    old = customer.avatar.name

    if avatar is not None:
        customer.avatar.save(avatar.name, avatar, save=False)
    elif remove_avatar:
        customer.avatar = ""
    customer.save()

    if old and customer.avatar.name != old:
        customer.avatar.storage.delete(old)
    return customer
