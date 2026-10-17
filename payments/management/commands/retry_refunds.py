from django.core.management.base import BaseCommand

from payments.refunds import retry_stuck_refunds


class Command(BaseCommand):
    help = (
        "Re-send refunds stuck in 'pending' (safe: the provider deduplicates by idempotency key)."
    )

    def add_arguments(self, parser):
        parser.add_argument("--older-than", type=int, default=10, help="minutes (default 10)")

    def handle(self, *args, **options):
        count = retry_stuck_refunds(options["older_than"])
        self.stdout.write(f"Retried {count} refund(s).")
