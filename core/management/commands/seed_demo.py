"""Fill the database with demo data: products, coupons, buyers with paid orders, and reviews.

Safe to run more than once: everything is looked up by name/code/username first.
"""

import random
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

from django.contrib.auth.models import User
from django.core.files import File
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from accounts.models import Customer
from catalog.models import Product, Review
from orders.models import Coupon, Order, OrderItem

ASSETS = Path(__file__).resolve().parents[2] / "seed_assets"

# name, description, price, stock, digital, image file in core/seed_assets
PRODUCTS = [
    ("Book", "A paperback you will actually finish.", "100.00", 30, False, "book.jpg"),
    (
        "Headphone",
        "Over-ear headphones with a 30 hour battery.",
        "150.00",
        12,
        False,
        "headphones.jpg",
    ),
    ("T-Shirt", "Soft 100% cotton tee, unisex fit.", "50.00", 80, False, "shirt.jpg"),
    ("Shoes", "Lightweight everyday running shoes.", "80.00", 20, False, "shoes.jpg"),
    ("Watch", "Stainless steel quartz watch.", "200.00", 4, False, "watch.jpg"),
    (
        "Ceramic Mug",
        "Hand-glazed 350 ml mug, dishwasher safe.",
        "14.00",
        40,
        False,
        "placeholder.png",
    ),
    (
        "Canvas Tote",
        "Heavy cotton tote with reinforced handles.",
        "22.50",
        25,
        False,
        "placeholder.png",
    ),
    (
        "Notebook Set",
        "Three dotted A5 notebooks, 120 gsm paper.",
        "18.00",
        60,
        False,
        "placeholder.png",
    ),
    (
        "Desk Lamp",
        "Dimmable LED lamp with a USB charging port.",
        "35.00",
        3,
        False,
        "placeholder.png",
    ),
    (
        "Photo Preset Pack",
        "50 Lightroom presets, as a download.",
        "12.00",
        999,
        True,
        "placeholder.png",
    ),
    (
        "Python Cheat Sheets",
        "Printable PDF reference bundle.",
        "9.00",
        999,
        True,
        "placeholder.png",
    ),
    ("Stainless Bottle", "750 ml insulated bottle.", "27.00", 0, False, "placeholder.png"),
]

COUPONS = [
    {"code": "WELCOME10", "kind": Coupon.Kind.PERCENT, "value": Decimal("10"), "min_order": "0"},
    {"code": "SAVE5", "kind": Coupon.Kind.FIXED, "value": Decimal("5"), "min_order": "30"},
]

BUYERS = ["alice", "bob", "carol"]
REVIEWS = [
    (5, "Exactly as described, arrived quickly."),
    (4, "Good quality for the price."),
    (3, "Fine, though the packaging was bulky."),
    (5, "Bought a second one as a gift."),
]


class Command(BaseCommand):
    help = "Create demo products, coupons, paid orders and reviews."

    def add_arguments(self, parser):
        parser.add_argument("--seed", type=int, default=7, help="Random seed, for repeatable data")

    def _attach_image(self, product, filename):
        """Copy a bundled picture into the configured storage (local disk or S3)."""
        path = ASSETS / filename
        with path.open("rb") as handle:
            product.image.save(filename, File(handle), save=True)

    @transaction.atomic
    def handle(self, *args, **options):
        rng = random.Random(options["seed"])

        products = []
        for name, description, price, stock, digital, image in PRODUCTS:
            product, created = Product.objects.get_or_create(
                name=name,
                defaults={
                    "description": description,
                    "price": Decimal(price),
                    "stock": stock,
                    "digital": digital,
                },
            )
            if not product.image:
                self._attach_image(product, image)
            if not created and not product.description:
                product.description = description  # fill in products that predate descriptions
                product.save(update_fields=["description"])
            products.append(product)
            self.stdout.write(f"{'created' if created else 'exists '} product {name}")

        for spec in COUPONS:
            _, created = Coupon.objects.get_or_create(
                code=spec["code"],
                defaults={**spec, "min_order": Decimal(spec["min_order"])},
            )
            self.stdout.write(f"{'created' if created else 'exists '} coupon {spec['code']}")

        now = timezone.now()
        for username in BUYERS:
            user, created = User.objects.get_or_create(
                username=username, defaults={"email": f"{username}@example.com"}
            )
            if created:
                user.set_unusable_password()  # demo buyers cannot log in
                user.save()
            customer, _ = Customer.objects.get_or_create(
                user=user, defaults={"name": username.title(), "email": user.email}
            )
            if Order.objects.filter(customer=customer, status=Order.Status.PAID).exists():
                continue

            bought = rng.sample(products, 3)
            for offset in range(1, 4):  # three past orders spread over the last two weeks
                order = Order.objects.create(
                    customer=customer,
                    status=Order.Status.PAID,
                    paid_at=now - timedelta(days=offset * 4),
                )
                for product in rng.sample(bought, 2):
                    OrderItem.objects.create(
                        order=order, product=product, quantity=rng.randint(1, 3)
                    )

            for product in bought:
                rating, comment = rng.choice(REVIEWS)
                Review.objects.get_or_create(
                    product=product, user=user, defaults={"rating": rating, "comment": comment}
                )
            self.stdout.write(f"created buyer {username} with paid orders and reviews")

        self.stdout.write(self.style.SUCCESS("Demo data ready."))
