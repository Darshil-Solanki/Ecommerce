from django.contrib.auth.signals import user_logged_in
from django.dispatch import receiver

from .cart import merge_guest_cart


@receiver(user_logged_in)
def merge_cart_on_login(sender, request, user, **kwargs):
    """Keep the cart a guest built before logging in."""
    merge_guest_cart(user, request.COOKIES.get("cart", ""))
