from django.contrib.auth.models import User
from django.db import models

from core.validators import validate_avatar_size, validate_image_extension


class Customer(models.Model):
    """Who an order belongs to. Registered users have one linked to their account; guests get
    a throwaway row per checkout."""

    user = models.OneToOneField(User, null=True, blank=True, on_delete=models.CASCADE)
    name = models.CharField(max_length=100, blank=True, default="")
    email = models.EmailField()
    avatar = models.ImageField(
        upload_to="avatars/",
        blank=True,
        validators=[validate_image_extension, validate_avatar_size],
    )
    email_verified_at = models.DateTimeField(null=True, blank=True, editable=False)

    def __str__(self) -> str:
        return self.name or self.email

    @property
    def email_verified(self) -> bool:
        return self.email_verified_at is not None
