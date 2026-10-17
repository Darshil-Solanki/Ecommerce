from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import FileExtensionValidator

IMAGE_EXTENSIONS = ["jpg", "jpeg", "png", "webp", "gif"]  # no SVG: it can carry scripts

validate_image_extension = FileExtensionValidator(IMAGE_EXTENSIONS)


def _limit(max_bytes: int, label: str):
    def validate(file) -> None:
        if file.size > max_bytes:
            raise ValidationError(f"{label} must be {max_bytes // (1024 * 1024)} MB or smaller.")

    return validate


def validate_product_image_size(file) -> None:
    _limit(settings.MAX_IMAGE_UPLOAD_BYTES, "Images")(file)


def validate_avatar_size(file) -> None:
    _limit(settings.MAX_AVATAR_UPLOAD_BYTES, "Pictures")(file)
