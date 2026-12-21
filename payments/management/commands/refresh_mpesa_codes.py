from django.core.management.base import BaseCommand
from django.db import transaction

from invoicing.models import Receipt
from payments.models import PaymentAttempt
from payments.services import extract_mpesa_code


class Command(BaseCommand):
    help = "Re-read M-Pesa receipt codes from stored PayHero responses and fix receipts that hold the wrong value."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Save the changes. Without it, only report.")

    def handle(self, *args, **options):
        apply = options["apply"]
        changed = 0
        for receipt in Receipt.objects.select_related("attempt").filter(attempt__method=PaymentAttempt.Method.MPESA):
            code = extract_mpesa_code(receipt.attempt.raw_response)
            if code == receipt.transaction_code:
                continue
            changed += 1
            self.stdout.write(f"{receipt.number}: '{receipt.transaction_code}' -> '{code or 'Not provided'}'")
            if apply:
                with transaction.atomic():
                    receipt.transaction_code = code
                    receipt.save(update_fields=["transaction_code"])
                    receipt.attempt.transaction_code = code
                    receipt.attempt.save(update_fields=["transaction_code"])
        verb = "updated" if apply else "would update (run with --apply)"
        self.stdout.write(f"{changed} receipt(s) {verb}.")
