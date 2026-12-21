from django.core.management.base import BaseCommand

from invoicing.models import Invoice


class Command(BaseCommand):
    help = "Mark unpaid invoices past their due date as overdue. Run daily from cron or a systemd timer."

    def handle(self, *args, **options):
        Invoice.objects.sync_overdue()
        self.stdout.write("Overdue status synced.")
