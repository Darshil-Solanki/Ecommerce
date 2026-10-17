import logging

from celery import shared_task
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.mail import send_mail

logger = logging.getLogger(__name__)


@shared_task(autoretry_for=(Exception,), retry_backoff=True, max_retries=3)
def send_verification_email(user_id: int) -> None:
    from .services import is_email_verified, verification_url

    user = get_user_model().objects.filter(pk=user_id).first()
    if user is None or not user.email or is_email_verified(user):
        return

    send_mail(
        subject="Confirm your email address",
        message=(
            f"Hi {user.get_username()},\n\n"
            f"Please confirm your email address by opening this link:\n\n"
            f"{verification_url(user)}\n\n"
            f"The link works for {settings.EMAIL_VERIFICATION_MAX_AGE // 3600} hours. "
            f"If you did not create an account, ignore this message.\n"
        ),
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=[user.email],
    )
    logger.info("Verification email sent to user %s", user.pk)
