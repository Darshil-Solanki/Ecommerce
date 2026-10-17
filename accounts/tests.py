import json
import re

from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.models import Customer
from accounts.services import (
    VerificationError,
    customer_for_user,
    is_email_verified,
    verification_token,
    verify_email,
)
from catalog.models import Product
from orders.models import Order, OrderItem

STRICT = {"REQUIRE_VERIFIED_EMAIL": True, "DEBUG": True, "STRIPE_SECRET_KEY": ""}
SHIPPING = {"address": "1 Road", "city": "Pune", "state": "MH", "zipcode": "411001"}


def register(client, username="ada", email="ada@example.com"):
    return client.post(
        reverse("register"),
        {
            "username": username,
            "email": email,
            "password1": "s3cret-pass-9",
            "password2": "s3cret-pass-9",
        },
    )


def link_in(message):
    return re.search(r"https?://\S+", message.body).group(0)


class VerificationEmailTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_registering_sends_a_verification_link(self):
        register(self.client)

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["ada@example.com"])
        self.assertIn("/accounts/verify/", link_in(mail.outbox[0]))

    @override_settings(SITE_URL="https://shop.example.com")
    def test_link_is_built_from_site_url(self):
        register(self.client, "bob", "bob@example.com")
        self.assertTrue(link_in(mail.outbox[0]).startswith("https://shop.example.com/"))

    def test_following_the_link_verifies_the_address(self):
        register(self.client)
        user = User.objects.get(username="ada")
        self.assertFalse(is_email_verified(user))

        response = self.client.get(link_in(mail.outbox[0]).replace("http://localhost:8000", ""))

        self.assertRedirects(response, reverse("store"))
        self.assertTrue(is_email_verified(user))

    def test_link_can_be_used_twice_without_harm(self):
        user = User.objects.create_user("ada", email="ada@example.com")
        token = verification_token(user)
        verify_email(token)
        first = Customer.objects.get(user=user).email_verified_at

        verify_email(token)

        self.assertEqual(Customer.objects.get(user=user).email_verified_at, first)

    def test_garbage_token_is_refused(self):
        with self.assertRaises(VerificationError):
            verify_email("not-a-token")

    @override_settings(EMAIL_VERIFICATION_MAX_AGE=-1)
    def test_expired_token_is_refused(self):
        user = User.objects.create_user("ada", email="ada@example.com")
        with self.assertRaisesMessage(VerificationError, "expired"):
            verify_email(verification_token(user))

    def test_token_dies_when_the_email_changes(self):
        user = User.objects.create_user("ada", email="ada@example.com")
        token = verification_token(user)
        user.email = "new@example.com"
        user.save()

        with self.assertRaises(VerificationError):
            verify_email(token)

    def test_token_for_a_deleted_user_is_refused(self):
        user = User.objects.create_user("ada", email="ada@example.com")
        token = verification_token(user)
        user.delete()
        with self.assertRaises(VerificationError):
            verify_email(token)

    def test_bad_link_in_the_browser_shows_an_error(self):
        response = self.client.get(reverse("verify_email", args=["junk"]), follow=True)
        self.assertContains(response, "not valid")

    def test_no_email_is_sent_to_an_account_without_an_address(self):
        user = User.objects.create_user("ghost")
        from accounts.services import send_verification

        send_verification(user)
        self.assertEqual(mail.outbox, [])

    def test_task_skips_an_already_verified_user(self):
        user = User.objects.create_user("ada", email="ada@example.com")
        verify_email(verification_token(user))
        from accounts.tasks import send_verification_email

        send_verification_email(user.pk)
        send_verification_email(999999)  # unknown user: nothing to do
        self.assertEqual(mail.outbox, [])


class ResendTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user("ada", password="x", email="ada@example.com")
        self.client.force_login(self.user)

    def test_resend_sends_a_new_link(self):
        response = self.client.post(reverse("resend_verification"))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(mail.outbox), 1)

    def test_resend_is_limited(self):
        for _ in range(3):
            self.client.post(reverse("resend_verification"))
        response = self.client.post(reverse("resend_verification"), follow=True)

        self.assertEqual(len(mail.outbox), 3)
        self.assertContains(response, "Too many requests")

    def test_verified_user_gets_no_email(self):
        verify_email(verification_token(self.user))
        self.client.post(reverse("resend_verification"))
        self.assertEqual(mail.outbox, [])

    def test_requires_login_and_post(self):
        self.client.logout()
        self.assertEqual(self.client.post(reverse("resend_verification")).status_code, 302)
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse("resend_verification")).status_code, 405)

    def test_banner_shows_until_verified(self):
        self.assertContains(self.client.get(reverse("store")), "Please confirm your email")
        verify_email(verification_token(self.user))
        self.assertNotContains(self.client.get(reverse("store")), "Please confirm your email")

    def test_banner_is_not_shown_to_guests(self):
        self.client.logout()
        self.assertNotContains(self.client.get(reverse("store")), "Please confirm your email")


@override_settings(**STRICT)
class VerificationIsRequiredTests(TestCase):
    def setUp(self):
        self.product = Product.objects.create(name="Tee", price="10.00", stock=5)
        self.user = User.objects.create_user("ada", password="x", email="ada@example.com")
        self.client.force_login(self.user)
        cart = Order.objects.create(customer=customer_for_user(self.user), status="open")
        OrderItem.objects.create(order=cart, product=self.product, quantity=1)

    def checkout(self):
        payload = {
            "form": {"name": "Ada", "email": "ada@example.com", "total": "10.00"},
            "shipping": SHIPPING,
        }
        return self.client.post(
            reverse("process_order"), json.dumps(payload), content_type="application/json"
        )

    def test_unverified_user_cannot_check_out(self):
        response = self.checkout()

        self.assertEqual(response.status_code, 400)
        self.assertIn("confirm your email", response.json()["error"])
        self.assertEqual(Order.objects.filter(status="pending").count(), 0)

    def test_verified_user_can_check_out(self):
        verify_email(verification_token(self.user))
        self.assertEqual(self.checkout().status_code, 200)

    @override_settings(REQUIRE_VERIFIED_EMAIL=False)
    def test_rule_can_be_switched_off(self):
        self.assertEqual(self.checkout().status_code, 200)

    def test_unverified_buyer_cannot_review(self):
        paid = Order.objects.create(customer=customer_for_user(self.user), status="paid")
        OrderItem.objects.create(order=paid, product=self.product, quantity=1)

        response = self.client.post(
            reverse("review_product", args=[self.product.pk]), {"rating": 5}, follow=True
        )

        self.assertContains(response, "confirm your email")
        self.assertEqual(self.product.reviews.count(), 0)

    def test_guest_checkout_is_not_blocked(self):
        self.client.logout()
        self.client.cookies["cart"] = json.dumps({str(self.product.pk): {"quantity": 1}})
        self.assertEqual(self.checkout().status_code, 200)


class PasswordResetTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(
            "ada", password="old-pass-123", email="ada@example.com"
        )

    def request_reset(self, email="ada@example.com"):
        return self.client.post(reverse("password_reset"), {"email": email})

    def test_reset_email_is_sent_and_the_flow_changes_the_password(self):
        self.assertRedirects(self.request_reset(), reverse("password_reset_done"))
        self.assertEqual(len(mail.outbox), 1)

        link = re.search(r"https?://\S+", mail.outbox[0].body).group(0)
        path = link.split("://", 1)[1].split("/", 1)[1]
        form_page = self.client.get("/" + path, follow=True)
        self.assertContains(form_page, "Choose a new password")

        done = self.client.post(
            form_page.redirect_chain[-1][0],
            {"new_password1": "brand-new-pass-77", "new_password2": "brand-new-pass-77"},
        )
        self.assertRedirects(done, reverse("password_reset_complete"))
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("brand-new-pass-77"))

    def test_resetting_proves_the_mailbox_so_the_address_counts_as_verified(self):
        self.request_reset()
        link = re.search(r"https?://\S+", mail.outbox[0].body).group(0)
        page = self.client.get("/" + link.split("://", 1)[1].split("/", 1)[1], follow=True)
        self.client.post(
            page.redirect_chain[-1][0],
            {"new_password1": "brand-new-pass-77", "new_password2": "brand-new-pass-77"},
        )
        self.assertTrue(is_email_verified(self.user))

    def test_unknown_address_gets_the_same_answer_and_no_email(self):
        response = self.request_reset("nobody@example.com")

        self.assertRedirects(response, reverse("password_reset_done"))
        self.assertEqual(mail.outbox, [])

    def test_used_link_is_rejected(self):
        self.request_reset()
        link = re.search(r"https?://\S+", mail.outbox[0].body).group(0)
        path = "/" + link.split("://", 1)[1].split("/", 1)[1]
        page = self.client.get(path, follow=True)
        set_url = page.redirect_chain[-1][0]
        data = {"new_password1": "brand-new-pass-77", "new_password2": "brand-new-pass-77"}
        self.client.post(set_url, data)

        again = self.client.get(path, follow=True)
        self.assertContains(again, "Link expired")

    def test_requests_are_limited_per_client(self):
        for _ in range(5):
            self.request_reset()
        response = self.request_reset()

        self.assertEqual(response.status_code, 429)
        self.assertEqual(len(mail.outbox), 5)

    def test_login_page_links_to_reset(self):
        self.assertContains(self.client.get(reverse("login")), reverse("password_reset"))
