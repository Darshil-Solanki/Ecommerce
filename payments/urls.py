from django.urls import path

from . import views

urlpatterns = [
    path("process_order/", views.process_order, name="process_order"),
    path("checkout/success/", views.checkout_success, name="checkout_success"),
    path("checkout/cancel/", views.checkout_cancel, name="checkout_cancel"),
    path("webhooks/stripe/", views.stripe_webhook, name="stripe_webhook"),
]
