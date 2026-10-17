from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import LoginView, PasswordResetConfirmView, PasswordResetView
from django.shortcuts import redirect, render
from django.urls import reverse_lazy
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from core.throttle import allow, client_ip

from .forms import ProfileForm, RegisterForm
from .services import (
    VerificationError,
    customer_for_user,
    is_email_verified,
    mark_verified,
    send_verification,
    update_profile,
    verify_email,
)

RESET_LIMIT = (5, 60 * 60)  # requests per hour per address
RESEND_LIMIT = (3, 60 * 60)
LOGIN_IP_LIMIT = (20, 15 * 60)  # attempts per 15 minutes from one address
LOGIN_USER_LIMIT = (10, 15 * 60)  # ... against one username
REGISTER_LIMIT = (10, 60 * 60)


class CartMergingLoginView(LoginView):
    template_name = "registration/login.html"

    def post(self, request, *args, **kwargs):
        username = request.POST.get("username", "").strip().lower()[:150]
        if not allow(f"login-ip:{client_ip(request)}", *LOGIN_IP_LIMIT) or not allow(
            f"login-user:{username}", *LOGIN_USER_LIMIT
        ):
            messages.error(request, "Too many sign-in attempts. Try again in a few minutes.")
            return self.render_to_response(self.get_context_data(form=self.get_form()), status=429)
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        # The login signal (orders/signals.py) has already merged the guest cart.
        response = super().form_valid(form)
        response.delete_cookie("cart")
        return response


def register(request):
    if request.user.is_authenticated:
        return redirect("store")

    if request.method == "POST":
        if not allow(f"register:{client_ip(request)}", *REGISTER_LIMIT):
            messages.error(request, "Too many sign-ups from this address. Try again later.")
            return render(
                request, "registration/register.html", {"form": RegisterForm()}, status=429
            )
        form = RegisterForm(request.POST)
        if form.is_valid():
            user = form.save()
            send_verification(user)
            login(request, user)  # merges the guest cart, as with any login
            messages.success(request, f"Welcome! We sent a confirmation link to {user.email}.")
            response = redirect("store")
            response.delete_cookie("cart")
            return response
    else:
        form = RegisterForm()
    return render(request, "registration/register.html", {"form": form})


def confirm_email(request, token):
    try:
        verify_email(token)
    except VerificationError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, "Thanks, your email address is confirmed.")
    return redirect("store")


@login_required
@require_POST
def resend_verification(request):
    if is_email_verified(request.user):
        messages.info(request, "Your email address is already confirmed.")
    elif not allow(f"resend:{request.user.pk}", *RESEND_LIMIT):
        messages.error(request, "Too many requests. Try again later.")
    else:
        send_verification(request.user)
        messages.success(request, f"We sent a new link to {request.user.email}.")
    target = request.POST.get("next", "")
    if not url_has_allowed_host_and_scheme(
        target, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        target = "store"
    return redirect(target)


class ThrottledPasswordResetView(PasswordResetView):
    template_name = "accounts/password_reset_form.html"
    email_template_name = "accounts/password_reset_email.txt"
    subject_template_name = "accounts/password_reset_subject.txt"
    success_url = reverse_lazy("password_reset_done")

    @property
    def extra_email_context(self):
        # Same rule as verification links: never build links from the request's Host header.
        return {"site_url": settings.SITE_URL.rstrip("/")}

    def post(self, request, *args, **kwargs):
        if not allow(f"reset:{client_ip(request)}", *RESET_LIMIT):
            messages.error(request, "Too many password reset requests. Try again later.")
            return self.render_to_response(self.get_context_data(form=self.get_form()), status=429)
        return super().post(request, *args, **kwargs)


class VerifyingPasswordResetConfirmView(PasswordResetConfirmView):
    template_name = "accounts/password_reset_confirm.html"
    success_url = reverse_lazy("password_reset_complete")

    def form_valid(self, form):
        # Whoever read the reset email controls the mailbox, so the address is proven too.
        response = super().form_valid(form)
        mark_verified(form.user)
        return response


@login_required
def profile(request):
    customer = customer_for_user(request.user)
    if request.method == "POST":
        form = ProfileForm(request.POST, request.FILES)
        if form.is_valid():
            update_profile(
                request.user,
                name=form.cleaned_data["name"],
                avatar=form.cleaned_data["avatar"],
                remove_avatar=form.cleaned_data["remove_avatar"],
            )
            messages.success(request, "Your profile was saved.")
            return redirect("profile")
    else:
        form = ProfileForm(initial={"name": customer.name})
    return render(request, "accounts/profile.html", {"form": form, "customer": customer})
