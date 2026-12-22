import secrets
from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.urls import reverse
from django.utils import timezone

CENT = Decimal("0.01")


def money(value):
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def new_token():
    # 24 random bytes -> 32 URL-safe characters, about 190 bits of entropy.
    return secrets.token_urlsafe(24)


class Counter(models.Model):
    """Gapless sequence numbers (INV-0001, RCT-0001). Call next() inside a transaction."""

    name = models.CharField(max_length=20, unique=True)
    value = models.PositiveIntegerField(default=0)

    @classmethod
    def next(cls, name, prefix):
        counter, _ = cls.objects.get_or_create(name=name)
        counter = cls.objects.select_for_update().get(pk=counter.pk)
        counter.value += 1
        counter.save(update_fields=["value"])
        return f"{prefix}-{counter.value:04d}"


class BusinessSettings(models.Model):
    """Singleton row holding the owner's branding and conversion rate."""

    business_name = models.CharField(max_length=150, default="My Business")
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=40, blank=True)
    kra_pin = models.CharField("KRA PIN", max_length=20, blank=True)
    logo = models.ImageField(upload_to="branding/", blank=True)
    signature = models.ImageField(upload_to="branding/", blank=True)
    kes_per_usd = models.DecimalField(
        "KES per 1 USD (for PayPal)", max_digits=10, decimal_places=4, default=Decimal("129.0000")
    )
    show_mpesa = models.BooleanField(
        "Show M-Pesa on invoices", default=True,
        help_text="Turn off to hide the Lipa na M-Pesa option on client invoice pages.",
    )
    show_paypal = models.BooleanField(
        "Show PayPal on invoices", default=True,
        help_text="Turn off to hide the PayPal option on client invoice pages.",
    )
    paypal_email = models.EmailField(
        "PayPal email", default="kemboimichael52@gmail.com",
        help_text="Shown to clients so they can send the payment to this PayPal account.",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = "business settings"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def __str__(self):
        return self.business_name


class Client(models.Model):
    name = models.CharField(max_length=150)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=40, blank=True)
    kra_pin = models.CharField("KRA PIN", max_length=20, blank=True)
    address = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class InvoiceQuerySet(models.QuerySet):
    def sync_overdue(self):
        """Flip unpaid invoices past their due date to overdue, and back if the due date moved."""
        today = timezone.localdate()
        self.filter(status=Invoice.Status.UNPAID, due_date__lt=today).update(status=Invoice.Status.OVERDUE)
        self.filter(status=Invoice.Status.OVERDUE, due_date__gte=today).update(status=Invoice.Status.UNPAID)


class Invoice(models.Model):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        UNPAID = "unpaid", "Unpaid"
        PAID = "paid", "Paid"
        OVERDUE = "overdue", "Overdue"

    number = models.CharField(max_length=20, unique=True, blank=True, editable=False)
    client = models.ForeignKey(Client, on_delete=models.PROTECT, related_name="invoices")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFT)
    issue_date = models.DateField(default=timezone.localdate)
    due_date = models.DateField(default=timezone.localdate)
    tax_rate = models.DecimalField("Tax %", max_digits=5, decimal_places=2, default=Decimal("0"))
    discount = models.DecimalField("Discount (KES)", max_digits=12, decimal_places=2, default=Decimal("0"))
    notes = models.TextField(blank=True)
    public_token = models.CharField(max_length=64, unique=True, default=new_token, editable=False)
    subtotal = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"), editable=False)
    tax_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"), editable=False)
    total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"), editable=False)
    paid_at = models.DateTimeField(null=True, blank=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = InvoiceQuerySet.as_manager()

    class Meta:
        ordering = ["-issue_date", "-id"]

    def __str__(self):
        return self.number or f"Draft #{self.pk}"

    # --- guards -------------------------------------------------------------
    def _db_status(self):
        if not self.pk:
            return None
        return Invoice.objects.filter(pk=self.pk).values_list("status", flat=True).first()

    def is_locked(self):
        return self._db_status() == self.Status.PAID

    def save(self, *args, **kwargs):
        if self.is_locked():
            raise ValidationError("Paid invoices cannot be edited.")
        if not self.number:
            with transaction.atomic():
                self.number = Counter.next("invoice", "INV")
                super().save(*args, **kwargs)
            return
        super().save(*args, **kwargs)

    def mark_paid(self, paid_at=None):
        """Only the payment service should call this, after a verified payment."""
        self.status = self.Status.PAID
        self.paid_at = paid_at or timezone.now()
        super().save(update_fields=["status", "paid_at", "updated_at"])

    # --- totals -------------------------------------------------------------
    def recalculate_totals(self):
        """Totals are always computed here on the server. Never trust submitted totals."""
        if self.is_locked():
            raise ValidationError("Paid invoices cannot be edited.")
        subtotal = sum((item.amount for item in self.items.all()), Decimal("0"))
        subtotal = money(subtotal)
        tax = money(subtotal * (self.tax_rate or 0) / Decimal("100"))
        total = subtotal + tax - money(self.discount or 0)
        self.subtotal = subtotal
        self.tax_amount = tax
        self.total = max(total, Decimal("0.00"))
        super().save(update_fields=["subtotal", "tax_amount", "total", "updated_at"])

    # --- display helpers ----------------------------------------------------
    @property
    def is_overdue(self):
        return self.status == self.Status.UNPAID and self.due_date < timezone.localdate()

    @property
    def balance_due(self):
        return Decimal("0.00") if self.status == self.Status.PAID else self.total

    @property
    def public_path(self):
        return reverse("public_invoice", args=[self.public_token])

    @property
    def public_url(self):
        return settings.SITE_URL + self.public_path


class LineItem(models.Model):
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="items")
    description = models.CharField(max_length=200)
    quantity = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("1"))
    unit_price = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    position = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["position", "id"]

    @property
    def amount(self):
        return money((self.quantity or 0) * (self.unit_price or 0))

    def save(self, *args, **kwargs):
        if self.invoice.is_locked():
            raise ValidationError("Paid invoices cannot be edited.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.invoice.is_locked():
            raise ValidationError("Paid invoices cannot be edited.")
        return super().delete(*args, **kwargs)

    def __str__(self):
        return self.description


class Receipt(models.Model):
    """Created only after a verified payment. One receipt per invoice."""

    number = models.CharField(max_length=20, unique=True, editable=False)
    invoice = models.OneToOneField(Invoice, on_delete=models.PROTECT, related_name="receipt")
    attempt = models.OneToOneField(
        "payments.PaymentAttempt", on_delete=models.PROTECT, related_name="receipt"
    )
    amount = models.DecimalField(max_digits=12, decimal_places=2, help_text="Amount actually charged")
    currency = models.CharField(max_length=3)
    amount_kes = models.DecimalField(max_digits=12, decimal_places=2, help_text="Invoice value credited in KES")
    balance = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    method = models.CharField(max_length=20)
    transaction_code = models.CharField(max_length=100)
    paid_at = models.DateTimeField()
    email_sent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-paid_at", "-id"]

    def save(self, *args, **kwargs):
        if not self.number:
            with transaction.atomic():
                self.number = Counter.next("receipt", "RCT")
                super().save(*args, **kwargs)
            return
        super().save(*args, **kwargs)

    def __str__(self):
        return self.number

    @property
    def public_path(self):
        return reverse("public_receipt_pdf", args=[self.invoice.public_token])
