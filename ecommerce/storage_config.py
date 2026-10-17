"""Where uploaded files go.

By default uploads are written to MEDIA_ROOT on local disk. Setting AWS_STORAGE_BUCKET_NAME
switches them to S3 or any S3-compatible service (MinIO, Cloudflare R2, DigitalOcean Spaces,
Backblaze B2) through django-storages. Nothing else in the code changes.
"""

import os


def _flag(env, name, default):
    value = env.get(name, "")
    return default if value == "" else value.lower() in ("1", "true", "yes", "on")


def s3_options(env=os.environ) -> dict | None:
    """Options for the S3 backend, or None when no bucket is configured."""
    bucket = env.get("AWS_STORAGE_BUCKET_NAME", "")
    if not bucket:
        return None

    options = {
        "bucket_name": bucket,
        "location": env.get("AWS_LOCATION", "media").strip("/"),
        # Public URLs by default (bucket policy or CDN decides who can read). Set
        # AWS_QUERYSTRING_AUTH=true for a private bucket: URLs are then signed and expire.
        "querystring_auth": _flag(env, "AWS_QUERYSTRING_AUTH", False),
        "querystring_expire": int(env.get("AWS_QUERYSTRING_EXPIRE", "3600")),
        # SigV4 is required by newer AWS regions and supported by every S3-compatible service.
        "signature_version": env.get("AWS_S3_SIGNATURE_VERSION", "s3v4"),
        "default_acl": None,  # rely on the bucket's own policy, as current S3 defaults require
        "file_overwrite": False,  # never replace someone else's file with the same name
    }
    # Credentials are optional: without them boto3 uses its normal chain (IAM role, profile...).
    for key, name in (
        ("access_key", "AWS_ACCESS_KEY_ID"),
        ("secret_key", "AWS_SECRET_ACCESS_KEY"),
        ("region_name", "AWS_S3_REGION_NAME"),
        ("endpoint_url", "AWS_S3_ENDPOINT_URL"),
        ("custom_domain", "AWS_S3_CUSTOM_DOMAIN"),
        ("addressing_style", "AWS_S3_ADDRESSING_STYLE"),  # "path" for MinIO
    ):
        if env.get(name):
            options[key] = env[name]
    return options


def build_storages(env=os.environ, *, debug: bool) -> dict:
    options = s3_options(env)
    if options is None:
        default = {"BACKEND": "django.core.files.storage.FileSystemStorage"}
    else:
        default = {"BACKEND": "storages.backends.s3.S3Storage", "OPTIONS": options}

    static = (
        "django.contrib.staticfiles.storage.StaticFilesStorage"
        if debug
        else "whitenoise.storage.CompressedStaticFilesStorage"
    )
    return {"default": default, "staticfiles": {"BACKEND": static}}
