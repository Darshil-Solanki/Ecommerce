from orders.cart import cart_for_request


def cart(request):
    """Makes `cart_items` available to the navbar on every page.

    The value is a callable, so the cart is only loaded when the template uses it,
    and it is loaded at most once per request.
    """

    def cart_items():
        if not hasattr(request, "_cart_view"):
            request._cart_view = cart_for_request(request)
        return request._cart_view.cart_items

    return {"cart_items": cart_items}
