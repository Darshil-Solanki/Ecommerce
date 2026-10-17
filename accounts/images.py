"""Cleaning up user-uploaded pictures before they are stored."""

import io
import uuid

from django.core.files.base import ContentFile
from PIL import Image, ImageOps, UnidentifiedImageError

AVATAR_SIZE = 512


class InvalidImage(ValueError):
    pass


def process_avatar(upload) -> ContentFile:
    """Re-encode an uploaded picture as a square-bounded JPEG with a random name.

    Re-encoding drops EXIF data (which can include GPS location) and anything hidden in the
    original file, and the random name means uploads can't overwrite or guess each other.
    """
    try:
        with Image.open(upload) as image:
            image = ImageOps.exif_transpose(image)  # honour the phone's rotation, then forget it
            image = image.convert("RGB")
            image.thumbnail((AVATAR_SIZE, AVATAR_SIZE))
            buffer = io.BytesIO()
            image.save(buffer, format="JPEG", quality=85, optimize=True)
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as error:
        raise InvalidImage("That file is not a valid image.") from error
    return ContentFile(buffer.getvalue(), name=f"{uuid.uuid4().hex}.jpg")
