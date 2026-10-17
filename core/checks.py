"""Deployment checks. The debug-on-a-public-site error runs with every `manage.py` command; the
production warnings run with `python manage.py check --deploy`."""

from urllib.parse import urlparse

from django.conf import settings
from django.core.checks import Error, Warning, register

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", ""}


@register()
def debug_on_a_public_site(app_configs, **kwargs):
    if settings.DEBUG and urlparse(settings.SITE_URL).hostname not in LOCAL_HOSTS:
        return [
            Error(
                "DJANGO_DEBUG is on but SITE_URL points at a public address.",
                hint="Debug mode shows stack traces, uses a fixed secret key and the fake "
                "payment gateway. Set DJANGO_DEBUG=false.",
                id="ecommerce.E001",
            )
        ]
    return []


@register(deploy=True)
def production_settings(app_configs, **kwargs):
    """Run with `python manage.py check --deploy`."""
    problems = []
    site = urlparse(settings.SITE_URL)
    if not settings.DEBUG:
        if site.scheme != "https":
            problems.append(
                Warning(
                    "SITE_URL is not https, so links in emails are not secure.",
                    hint="Set SITE_URL=https://your-domain.",
                    id="ecommerce.W001",
                )
            )
        if not settings.REDIS_URL:
            problems.append(
                Warning(
                    "No REDIS_URL: rate limits and the cache are per worker process.",
                    hint="With 3 workers a limit of 5 per hour is really up to 15.",
                    id="ecommerce.W002",
                )
            )
        if settings.TRUSTED_PROXY_COUNT == 0 and not settings.SECURE_PROXY_SSL_HEADER:
            problems.append(
                Warning(
                    "Neither DJANGO_BEHIND_PROXY nor TRUSTED_PROXY_COUNT is set.",
                    hint="Behind a reverse proxy, every visitor then shares one rate-limit "
                    "bucket and request URLs are built with http://. Ignore this if the app "
                    "is exposed directly.",
                    id="ecommerce.W003",
                )
            )
    return problems
