from django import forms

from .models import Refund


class CheckoutForm(forms.Form):
    """Shape and length checks for the checkout payload. Business rules live in services."""

    total = forms.DecimalField(max_digits=10, decimal_places=2)
    name = forms.CharField(max_length=100, required=False)
    email = forms.EmailField(max_length=254, required=False)
    address = forms.CharField(max_length=200, required=False)
    city = forms.CharField(max_length=100, required=False)
    state = forms.CharField(max_length=100, required=False)
    zipcode = forms.CharField(max_length=10, required=False)
    coupon = forms.CharField(max_length=40, required=False)


class RefundForm(forms.Form):
    """Staff form. Leave the amount empty to refund everything that is still refundable."""

    amount = forms.DecimalField(
        max_digits=10, decimal_places=2, min_value=0.01, required=False, help_text="Blank = all"
    )
    reason = forms.ChoiceField(
        choices=[
            (value, label)
            for value, label in Refund.Reason.choices
            if value != Refund.Reason.UNFULFILLED  # reserved for the automatic refund
        ]
    )
    note = forms.CharField(max_length=300, required=False)
    restock = forms.BooleanField(
        required=False, help_text="Put the items back in stock (whole-order refunds only)"
    )
