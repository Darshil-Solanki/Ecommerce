import io
import shutil
import tempfile
from pathlib import Path
from unittest.mock import patch

import boto3
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from moto import mock_aws
from PIL import Image

from accounts.models import Customer
from accounts.services import customer_for_user
from catalog.models import Product
from ecommerce.storage_config import build_storages, s3_options

BUCKET = "shop-uploads"
S3_ENV = {"AWS_STORAGE_BUCKET_NAME": BUCKET}


def png_bytes(size=(40, 20), color="red", fmt="PNG", exif=None):
    buffer = io.BytesIO()
    image = Image.new("RGB", size, color)
    kwargs = {"exif": exif} if exif else {}
    image.save(buffer, format=fmt, **kwargs)
    return buffer.getvalue()


def upload(name="pic.png", data=None, content_type="image/png"):
    return SimpleUploadedFile(name, data if data is not None else png_bytes(), content_type)


class StorageConfigTests(SimpleTestCase):
    def test_default_is_local_disk(self):
        storages = build_storages({}, debug=True)
        self.assertEqual(
            storages["default"], {"BACKEND": "django.core.files.storage.FileSystemStorage"}
        )
        self.assertIsNone(s3_options({}))

    def test_an_empty_bucket_name_counts_as_unset(self):
        self.assertIsNone(s3_options({"AWS_STORAGE_BUCKET_NAME": ""}))

    def test_bucket_name_turns_on_s3_with_safe_defaults(self):
        storage = build_storages(S3_ENV, debug=False)["default"]

        self.assertEqual(storage["BACKEND"], "storages.backends.s3.S3Storage")
        options = storage["OPTIONS"]
        self.assertEqual(options["bucket_name"], BUCKET)
        self.assertEqual(options["location"], "media")
        self.assertFalse(options["querystring_auth"])
        self.assertFalse(options["file_overwrite"])
        self.assertIsNone(options["default_acl"])
        for key in ("access_key", "secret_key", "endpoint_url", "custom_domain", "region_name"):
            self.assertNotIn(key, options)  # left to boto3's own credential chain

    def test_every_option_can_be_set_from_the_environment(self):
        env = {
            **S3_ENV,
            "AWS_ACCESS_KEY_ID": "id",
            "AWS_SECRET_ACCESS_KEY": "secret",
            "AWS_S3_REGION_NAME": "eu-west-1",
            "AWS_S3_ENDPOINT_URL": "http://minio:9000",
            "AWS_S3_CUSTOM_DOMAIN": "cdn.example.com",
            "AWS_S3_ADDRESSING_STYLE": "path",
            "AWS_LOCATION": "/uploads/",
            "AWS_QUERYSTRING_AUTH": "true",
            "AWS_QUERYSTRING_EXPIRE": "60",
        }

        options = s3_options(env)

        self.assertEqual(options["access_key"], "id")
        self.assertEqual(options["secret_key"], "secret")
        self.assertEqual(options["region_name"], "eu-west-1")
        self.assertEqual(options["endpoint_url"], "http://minio:9000")
        self.assertEqual(options["custom_domain"], "cdn.example.com")
        self.assertEqual(options["addressing_style"], "path")
        self.assertEqual(options["location"], "uploads")
        self.assertTrue(options["querystring_auth"])
        self.assertEqual(options["querystring_expire"], 60)

    def test_static_files_storage_follows_debug(self):
        self.assertIn(
            "StaticFilesStorage", build_storages({}, debug=True)["staticfiles"]["BACKEND"]
        )
        self.assertIn("whitenoise", build_storages({}, debug=False)["staticfiles"]["BACKEND"])

    def test_this_test_run_uses_local_storage(self):
        from django.conf import settings

        self.assertFalse(settings.USE_S3)


class MediaDirMixin:
    """Point local uploads at a throwaway folder."""

    def setUp(self):
        super().setUp()
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        override = override_settings(MEDIA_ROOT=self.media)
        override.enable()
        self.addCleanup(override.disable)


class LocalUploadTests(MediaDirMixin, TestCase):
    def test_product_image_is_saved_under_products_in_media_root(self):
        product = Product.objects.create(name="Tee", price=1, image=upload("tee.png"))

        self.assertTrue(product.image.name.startswith("products/tee"))
        self.assertTrue((Path(self.media) / product.image.name).exists())
        self.assertEqual(product.image_url, f"/media/{product.image.name}")

    def test_uploaded_files_are_served_with_debug_off(self):
        data = png_bytes()
        product = Product.objects.create(name="Tee", price=1, image=upload("tee.png", data))

        response = self.client.get(product.image_url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), data)
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")

    def test_media_route_cannot_read_files_outside_the_folder(self):
        for path in ("/media/../manage.py", "/media/..%2fmanage.py", "/media/%2e%2e/manage.py"):
            self.assertIn(self.client.get(path).status_code, (400, 404), path)

    def test_missing_file_is_a_404(self):
        self.assertEqual(self.client.get("/media/products/nope.png").status_code, 404)

    def test_product_without_an_image_has_no_url(self):
        self.assertEqual(Product.objects.create(name="Tee", price=1).image_url, "")

    def test_the_store_page_shows_the_uploaded_image(self):
        product = Product.objects.create(name="Tee", price=1, image=upload("tee.png"))
        self.assertContains(self.client.get(reverse("store")), product.image_url)


class ImageValidationTests(TestCase):
    def check(self, file):
        product = Product(name="Tee", price=1, image=file)
        product.full_clean()

    def test_png_is_accepted(self):
        self.check(upload("ok.png"))

    def test_svg_and_other_extensions_are_refused(self):
        for name in ("evil.svg", "run.exe", "page.html", "photo.png.php"):
            with self.assertRaises(ValidationError, msg=name):
                self.check(upload(name, b"<svg></svg>"))

    def test_oversized_images_are_refused(self):
        with (
            override_settings(MAX_IMAGE_UPLOAD_BYTES=100),
            self.assertRaisesMessage(ValidationError, "smaller"),
        ):
            self.check(upload("big.png", png_bytes((200, 200))))

    def test_admin_add_form_accepts_an_image_and_rejects_text_posing_as_one(self):
        staff = User.objects.create_superuser("boss", "b@example.com", "x")
        self.client.force_login(staff)
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        data = {"name": "Cap", "description": "", "price": "5.00", "stock": "3"}

        with override_settings(MEDIA_ROOT=tmp):
            bad = self.client.post(
                reverse("admin:catalog_product_add"),
                {**data, "image": upload("cap.png", b"not an image at all")},
            )
            self.assertEqual(bad.status_code, 200)
            self.assertEqual(Product.objects.count(), 0)

            good = self.client.post(
                reverse("admin:catalog_product_add"), {**data, "image": upload("cap.png")}
            )
            self.assertEqual(good.status_code, 302)
            self.assertTrue(Product.objects.get().image.name.startswith("products/cap"))


class S3UploadTests(TestCase):
    """Runs against moto, an in-process fake of S3, with the storage chosen by environment
    variables exactly as in production."""

    def setUp(self):
        mock = mock_aws()
        mock.start()
        self.addCleanup(mock.stop)
        self.s3 = boto3.client("s3", region_name="us-east-1")
        self.s3.create_bucket(Bucket=BUCKET)

    def storage_settings(self, **env):
        return override_settings(
            STORAGES=build_storages(
                {**S3_ENV, "AWS_S3_REGION_NAME": "us-east-1", **env}, debug=False
            ),
            USE_S3=True,
        )

    def keys(self):
        listing = self.s3.list_objects_v2(Bucket=BUCKET)
        return [item["Key"] for item in listing.get("Contents", [])]

    def test_product_image_goes_to_the_bucket_not_the_disk(self):
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        with self.storage_settings(), override_settings(MEDIA_ROOT=media):
            data = png_bytes()
            product = Product.objects.create(name="Tee", price=1, image=upload("tee.png", data))

            [key] = self.keys()
            self.assertTrue(key.startswith("media/products/tee"))
            self.assertEqual(self.s3.get_object(Bucket=BUCKET, Key=key)["Body"].read(), data)
            self.assertEqual(list(Path(media).iterdir()), [])  # nothing written locally
            self.assertEqual(product.image_url, f"https://{BUCKET}.s3.amazonaws.com/{key}")

    def test_custom_domain_is_used_for_urls(self):
        with self.storage_settings(AWS_S3_CUSTOM_DOMAIN="cdn.example.com"):
            product = Product.objects.create(name="Tee", price=1, image=upload("tee.png"))
            self.assertTrue(product.image_url.startswith("https://cdn.example.com/media/products/"))

    def test_private_buckets_get_signed_urls(self):
        with self.storage_settings(AWS_QUERYSTRING_AUTH="true"):
            product = Product.objects.create(name="Tee", price=1, image=upload("tee.png"))
            self.assertIn("X-Amz-Signature", product.image_url)

    def test_same_filename_twice_does_not_overwrite(self):
        with self.storage_settings():
            first = Product.objects.create(name="A", price=1, image=upload("same.png"))
            second = Product.objects.create(name="B", price=1, image=upload("same.png"))
            self.assertNotEqual(first.image.name, second.image.name)
            self.assertEqual(len(self.keys()), 2)

    def test_media_route_is_not_mounted_when_s3_is_active(self):
        # The urlconf is built at import time from USE_S3, so check it the same way.
        from importlib import reload

        import ecommerce.urls as urls

        with override_settings(USE_S3=True):
            reload(urls)
            self.assertFalse(any("media" in str(p.pattern) for p in urls.urlpatterns))
        reload(urls)  # restore for the other tests

    def test_avatar_upload_is_stored_in_the_bucket_and_replaced_cleanly(self):
        user = User.objects.create_user("ada", password="x", email="ada@example.com")
        self.client.force_login(user)
        with self.storage_settings():
            self.client.post(reverse("profile"), {"name": "Ada", "avatar": upload("me.png")})
            [first] = self.keys()
            self.assertTrue(first.startswith("media/avatars/"))

            self.client.post(reverse("profile"), {"name": "Ada", "avatar": upload("me2.png")})
            [second] = self.keys()
            self.assertNotEqual(first, second)  # the old picture was deleted

            self.client.post(reverse("profile"), {"name": "Ada", "remove_avatar": "on"})
            self.assertEqual(self.keys(), [])

    def test_seed_demo_puts_its_pictures_in_the_bucket(self):
        with self.storage_settings():
            call_command("seed_demo", stdout=io.StringIO())
            keys = self.keys()
            self.assertTrue(any(key.endswith("book.jpg") or "/book" in key for key in keys))
            self.assertGreaterEqual(len(keys), 6)


class AvatarTests(MediaDirMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user("ada", password="x", email="ada@example.com")
        self.client.force_login(self.user)

    def post(self, **fields):
        return self.client.post(reverse("profile"), {"name": "Ada", **fields})

    def avatar(self):
        return Customer.objects.get(user=self.user).avatar

    def test_profile_requires_login(self):
        self.client.logout()
        self.assertEqual(self.client.get(reverse("profile")).status_code, 302)

    def test_page_renders_and_navbar_links_to_it(self):
        self.assertContains(self.client.get(reverse("profile")), "Your profile")
        self.assertContains(self.client.get(reverse("store")), reverse("profile"))

    def test_name_can_be_changed_without_a_picture(self):
        response = self.client.post(reverse("profile"), {"name": "Ada L."})
        self.assertRedirects(response, reverse("profile"))
        self.assertEqual(customer_for_user(self.user).name, "Ada L.")
        self.assertFalse(self.avatar())

    def test_picture_is_resized_reencoded_and_given_a_random_name(self):
        self.post(avatar=upload("Holiday Photo.png", png_bytes((2000, 1000))))

        name = self.avatar().name
        self.assertRegex(name, r"^avatars/[0-9a-f]{32}\.jpg$")
        with Image.open(Path(self.media) / name) as stored:
            self.assertEqual(stored.format, "JPEG")
            self.assertEqual(max(stored.size), 512)

    def test_exif_data_is_removed_and_rotation_applied(self):
        exif = Image.Exif()
        exif[0x010F] = "SecretCameraMaker"
        exif[0x0112] = 6  # rotated 90 degrees
        photo = png_bytes((40, 20), fmt="JPEG", exif=exif)

        self.post(avatar=upload("p.jpg", photo, "image/jpeg"))

        path = Path(self.media) / self.avatar().name
        with Image.open(path) as stored:
            self.assertEqual(len(stored.getexif()), 0)
            self.assertEqual(stored.size, (20, 40))
        self.assertNotIn(b"SecretCameraMaker", path.read_bytes())

    def test_text_posing_as_an_image_is_rejected(self):
        response = self.post(avatar=upload("me.png", b"<script>alert(1)</script>"))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.avatar())
        self.assertEqual(list(Path(self.media).glob("**/*.*")), [])

    def test_disallowed_extension_is_rejected(self):
        response = self.post(avatar=upload("me.svg", b"<svg/>", "image/svg+xml"))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.avatar())

    def test_oversized_picture_is_rejected(self):
        with override_settings(MAX_AVATAR_UPLOAD_BYTES=100):
            response = self.post(avatar=upload("big.png", png_bytes((300, 300))))
        self.assertContains(response, "smaller")
        self.assertFalse(self.avatar())

    def test_decompression_bomb_is_rejected_not_crashed_on(self):
        with patch("accounts.images.Image.open", side_effect=Image.DecompressionBombError("big")):
            response = self.post(avatar=upload("me.png"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "valid image")
        self.assertFalse(self.avatar())

    def test_process_avatar_turns_a_decompression_bomb_into_a_clean_error(self):
        from accounts.images import InvalidImage, process_avatar

        with (
            patch("accounts.images.Image.open", side_effect=Image.DecompressionBombError("big")),
            self.assertRaises(InvalidImage),
        ):
            process_avatar(upload())

    def test_replacing_a_picture_deletes_the_old_file(self):
        self.post(avatar=upload("a.png"))
        first = Path(self.media) / self.avatar().name
        self.post(avatar=upload("b.png"))

        self.assertFalse(first.exists())
        self.assertTrue((Path(self.media) / self.avatar().name).exists())

    def test_removing_the_picture_deletes_the_file(self):
        self.post(avatar=upload("a.png"))
        stored = Path(self.media) / self.avatar().name

        self.post(remove_avatar="on")

        self.assertFalse(stored.exists())
        self.assertFalse(self.avatar())

    def test_profile_page_shows_the_current_picture(self):
        self.post(avatar=upload("a.png"))
        self.assertContains(self.client.get(reverse("profile")), self.avatar().url)


class SeedImagesTests(MediaDirMixin, TestCase):
    def test_seeded_products_get_their_pictures(self):
        call_command("seed_demo", stdout=io.StringIO())

        self.assertFalse(Product.objects.filter(image="").exists())
        for product in Product.objects.all():
            self.assertTrue((Path(self.media) / product.image.name).exists())

    def test_existing_pictures_are_left_alone(self):
        Product.objects.create(name="Book", price=1, image="book.jpg")
        call_command("seed_demo", stdout=io.StringIO())
        self.assertEqual(Product.objects.get(name="Book").image.name, "book.jpg")
