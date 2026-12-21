import uuid

from django.db import models
from django.db.models import Q


def new_reference():
    return uuid.uuid4().hex


class PaymentAttempt(models.Model):
    """One attempt to pay an invoice. Each attempt has its own unique external_reference."""

    class Method(models.TextChoices):
        MPESA = "mpesa", "M-Pesa"
        PAYPAL = "paypal", "PayPal"

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        SUCCEEDED = "succeeded", "Succeeded"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Cancelled"

    invoice = models.ForeignKey("invoicing.Invoice", on_delete=models.PROTECT, related_name="attempts")
    method = models.CharField(max_length=10, choices=Method.choices)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    external_reference = models.CharField(max_length=64, unique=True, default=new_reference)
    # PayHero: the `reference` returned by STK push. PayPal: the order id.
    provider_reference = models.CharField(max_length=128, blank=True)
    phone_number = models.CharField(max_length=20, blank=True)
    currency = models.CharField(max_length=3)
    amount = models.DecimalField("amount charged", max_digits=12, decimal_places=2)
    kes_amount = models.DecimalField("invoice total in KES", max_digits=12, decimal_places=2)
    transaction_code = models.CharField(max_length=100, blank=True)
    failure_reason = models.CharField(max_length=255, blank=True)
    raw_response = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["provider_reference"],
                condition=~Q(provider_reference=""),
                name="unique_provider_reference",
            ),
        ]

    def __str__(self):
        return f"{self.get_method_display()} {self.external_reference[:8]} ({self.status})"
