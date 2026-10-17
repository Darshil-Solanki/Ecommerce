from django.apps import AppConfig


class CoreConfig(AppConfig):
    """Project glue: health check, request-id middleware, demo data, async logging."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "core"

    def ready(self):
        from ecommerce.log_config import start_async_logging

        from . import checks  # noqa: F401  (registers the deployment checks)

        start_async_logging()
