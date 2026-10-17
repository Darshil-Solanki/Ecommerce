from django import forms
from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.models import User

from core.validators import validate_avatar_size, validate_image_extension

from .images import InvalidImage, process_avatar


class RegisterForm(UserCreationForm):
    email = forms.EmailField(max_length=254)

    class Meta(UserCreationForm.Meta):
        fields = ("username", "email")

    def clean_email(self):
        email = self.cleaned_data["email"].strip()
        if User.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError("An account with this email already exists.")
        return email

    def save(self, commit=True):
        user = super().save(commit=False)
        user.email = self.cleaned_data["email"]
        if commit:
            user.save()
        return user


class ProfileForm(forms.Form):
    name = forms.CharField(max_length=100, required=False)
    avatar = forms.ImageField(
        required=False, validators=[validate_image_extension, validate_avatar_size]
    )
    remove_avatar = forms.BooleanField(required=False)

    def clean_avatar(self):
        upload = self.cleaned_data.get("avatar")
        if not upload:
            return None
        try:
            return process_avatar(upload)
        except InvalidImage as error:
            raise forms.ValidationError(str(error)) from error
