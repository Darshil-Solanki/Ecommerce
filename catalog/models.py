from django.contrib.auth.models import User
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.templatetags.static import static

from core.validators import validate_image_extension, validate_product_image_size


class Product(models.Model):
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True, default="")
    price = models.DecimalField(max_digits=10, decimal_places=2)
    stock = models.PositiveIntegerField(default=0)
    digital = models.BooleanField(default=False, blank=True)
    image = models.ImageField(
        upload_to="products/",
        null=True,
        blank=True,
        validators=[validate_image_extension, validate_product_image_size],
    )

    def __str__(self) -> str:
        return self.name

    @property
    def image_url(self) -> str:
        try:
            return self.image.url
        except ValueError:  # no file attached
            return ""

    @property
    def display_image_url(self) -> str:
        """The picture to show: the product's own, or the bundled placeholder."""
        return self.image_url or static("images/placeholder.png")


class Review(models.Model):
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="reviews")
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="reviews")
    rating = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(5)]
    )
    comment = models.TextField(blank=True, default="", max_length=2000)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created"]
        constraints = [
            models.UniqueConstraint(fields=["product", "user"], name="one_review_per_user"),
            models.CheckConstraint(
                condition=models.Q(rating__gte=1, rating__lte=5), name="review_rating_1_to_5"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.rating}/5 for {self.product_id} by {self.user_id}"
