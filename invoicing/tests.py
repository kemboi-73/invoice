from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from invoicing.models import BusinessSettings, Client, Invoice, LineItem
from invoicing.utils import mailto_url, normalise_ke_phone, whatsapp_url

TEST_OVERRIDES = dict(SECURE_SSL_REDIRECT=False, SITE_URL="https://billing.example.test")


@override_settings(**TEST_OVERRIDES)
class InvoiceTestBase(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("owner", password="a-long-test-password-123")
        self.client_obj = Client.objects.create(name="Acme Ltd", email="ap@acme.test", phone="0712345678")
        BusinessSettings.load()

    def make_invoice(self, *, lines=(("Design", "2", "1000"),), tax="0", discount="0",
                     status=Invoice.Status.UNPAID, due_days=14):
        today = timezone.localdate()
        inv = Invoice(
            client=self.client_obj,
            issue_date=today,
            due_date=today + timedelta(days=due_days),
            tax_rate=Decimal(tax),
            discount=Decimal(discount),
            status=status,
        )
        inv.save()
        for i, (desc, qty, price) in enumerate(lines):
            LineItem.objects.create(invoice=inv, description=desc, quantity=Decimal(qty),
                                    unit_price=Decimal(price), position=i)
        inv.recalculate_totals()
        inv.refresh_from_db()
        return inv

    def pay(self, inv, amount=None):
        """Record a verified payment the way the payment service does: one receipt, then re-derive the status."""
        from payments.models import PaymentAttempt
        from invoicing.models import Receipt
        amount = inv.balance_due if amount is None else Decimal(amount)
        balance_after = max(inv.balance_due - amount, Decimal("0"))  # computed before this receipt exists
        attempt = PaymentAttempt.objects.create(
            invoice=inv, method="mpesa", status="succeeded", currency="KES",
            amount=amount, kes_amount=amount, transaction_code="TRD2W8SH4",
        )
        receipt = Receipt.objects.create(
            invoice=inv, attempt=attempt, amount=amount, currency="KES", amount_kes=amount,
            balance=balance_after, method="M-Pesa",
            transaction_code="TRD2W8SH4", paid_at=timezone.now(),
        )
        inv.recompute_status()
        inv.refresh_from_db()
        return receipt


class InvoiceModelTests(InvoiceTestBase):
    def test_numbers_are_sequential(self):
        a = self.make_invoice()
        b = self.make_invoice()
        self.assertEqual(a.number, "INV-0001")
        self.assertEqual(b.number, "INV-0002")

    def test_totals_are_computed_on_the_server(self):
        inv = self.make_invoice(lines=(("A", "2", "1000.50"), ("B", "1", "99.99")), tax="16", discount="100")
        self.assertEqual(inv.subtotal, Decimal("2100.99"))
        self.assertEqual(inv.tax_amount, Decimal("336.16"))
        self.assertEqual(inv.total, Decimal("2337.15"))

    def test_discount_cannot_make_total_negative(self):
        inv = self.make_invoice(lines=(("A", "1", "50"),), discount="500")
        self.assertEqual(inv.total, Decimal("0.00"))

    def test_paid_invoice_is_locked(self):
        inv = self.make_invoice()
        self.pay(inv)
        inv.refresh_from_db()
        inv.notes = "tamper"
        with self.assertRaises(ValidationError):
            inv.save()
        with self.assertRaises(ValidationError):
            inv.recalculate_totals()
        with self.assertRaises(ValidationError):
            LineItem.objects.create(invoice=inv, description="x", quantity=1, unit_price=1)
        item = inv.items.first()
        with self.assertRaises(ValidationError):
            item.delete()
        inv.refresh_from_db()
        self.assertEqual(inv.notes, "")

    def test_overdue_sync_both_ways(self):
        past = self.make_invoice(due_days=-3)
        future = self.make_invoice(due_days=5)
        Invoice.objects.sync_overdue()
        past.refresh_from_db()
        future.refresh_from_db()
        self.assertEqual(past.status, Invoice.Status.OVERDUE)
        self.assertEqual(future.status, Invoice.Status.UNPAID)
        # Moving the due date into the future clears overdue.
        Invoice.objects.filter(pk=past.pk).update(due_date=timezone.localdate() + timedelta(days=2))
        Invoice.objects.sync_overdue()
        past.refresh_from_db()
        self.assertEqual(past.status, Invoice.Status.UNPAID)

    def test_public_tokens_are_long_and_unique(self):
        a = self.make_invoice()
        b = self.make_invoice()
        self.assertGreaterEqual(len(a.public_token), 32)
        self.assertNotEqual(a.public_token, b.public_token)


class PhoneAndShareTests(TestCase):
    def test_kenyan_numbers_normalise(self):
        self.assertEqual(normalise_ke_phone("0712 345 678"), "254712345678")
        self.assertEqual(normalise_ke_phone("+254 712 345 678"), "254712345678")
        self.assertEqual(normalise_ke_phone("254110000000"), "254110000000")
        self.assertEqual(normalise_ke_phone("12345"), "")
        self.assertEqual(normalise_ke_phone(""), "")

    def test_whatsapp_and_mailto_links(self):
        self.assertTrue(whatsapp_url("0712345678", "hi").startswith("https://wa.me/254712345678?text=hi"))
        self.assertEqual(whatsapp_url("", "hi"), "https://wa.me/?text=hi")
        self.assertIn("subject=Invoice%20INV-1", mailto_url("a@b.test", "Invoice INV-1", "body"))


@override_settings(**TEST_OVERRIDES)
class OwnerViewTests(InvoiceTestBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def test_owner_pages_require_login(self):
        self.client.logout()
        for name in ["dashboard", "invoice_list", "invoice_create", "client_list", "receipt_list", "business_settings"]:
            resp = self.client.get(reverse(name))
            self.assertEqual(resp.status_code, 302, name)
            self.assertIn("/login/", resp["Location"])

    def test_create_invoice_from_form_computes_totals(self):
        today = timezone.localdate().isoformat()
        resp = self.client.post(reverse("invoice_create"), {
            "client": self.client_obj.pk,
            "issue_date": today,
            "due_date": today,
            "tax_rate": "16",
            "discount": "0",
            "notes": "",
            "save_as_draft": "",
            "items-TOTAL_FORMS": "2",
            "items-INITIAL_FORMS": "0",
            "items-MIN_NUM_FORMS": "0",
            "items-MAX_NUM_FORMS": "1000",
            "items-0-description": "Consulting",
            "items-0-quantity": "3",
            "items-0-unit_price": "500",
            "items-1-description": "",
            "items-1-quantity": "",
            "items-1-unit_price": "",
        })
        inv = Invoice.objects.get()
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(inv.status, Invoice.Status.UNPAID)
        self.assertEqual(inv.total, Decimal("1740.00"))

    def test_paid_invoice_edit_is_refused(self):
        inv = self.make_invoice()
        self.pay(inv)
        resp = self.client.get(reverse("invoice_edit", args=[inv.pk]), follow=True)
        self.assertContains(resp, "Paid invoices cannot be edited.")
        resp = self.client.post(reverse("invoice_edit", args=[inv.pk]), {"client": self.client_obj.pk})
        self.assertEqual(resp.status_code, 302)
        inv.refresh_from_db()
        self.assertEqual(inv.status, Invoice.Status.PAID)

    def test_dashboard_totals(self):
        self.make_invoice(lines=(("A", "1", "100"),))  # unpaid 100
        paid = self.make_invoice(lines=(("B", "1", "250"),))
        self.pay(paid)
        self.make_invoice(lines=(("C", "1", "40"),), due_days=-5)  # overdue 40
        resp = self.client.get(reverse("dashboard"))
        self.assertEqual(resp.context["totals"]["paid"], Decimal("250.00"))
        self.assertEqual(resp.context["totals"]["unpaid"], Decimal("100.00"))
        self.assertEqual(resp.context["totals"]["overdue"], Decimal("40.00"))

    def test_new_invoice_form_is_not_a_draft_by_default(self):
        from invoicing.forms import InvoiceForm
        self.assertFalse(InvoiceForm(instance=Invoice()).fields["save_as_draft"].initial)

    def test_issuing_a_draft_makes_it_shareable(self):
        inv = self.make_invoice(status=Invoice.Status.DRAFT)
        resp = self.client.get(reverse("invoice_detail", args=[inv.pk]))
        self.assertContains(resp, "Issue &amp; share")
        self.client.post(reverse("invoice_issue", args=[inv.pk]))
        inv.refresh_from_db()
        self.assertEqual(inv.status, Invoice.Status.UNPAID)
        resp = self.client.get(reverse("invoice_detail", args=[inv.pk]))
        self.assertContains(resp, "Copy payment link")
        self.assertContains(resp, "WhatsApp")

    def test_pdf_without_engine_shows_message_not_500(self):
        from unittest import mock
        from invoicing import documents
        inv = self.make_invoice()
        with mock.patch("invoicing.documents.invoice_pdf", side_effect=documents.PDFUnavailable("no gtk")):
            resp = self.client.get(reverse("invoice_pdf", args=[inv.pk]), follow=True)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "no gtk")

    def test_draft_is_not_public(self):
        inv = self.make_invoice(status=Invoice.Status.DRAFT)
        resp = self.client.get(reverse("public_invoice", args=[inv.public_token]))
        self.assertEqual(resp.status_code, 404)

    def test_settings_page_saves(self):
        resp = self.client.post(reverse("business_settings"), {
            "business_name": "Kemboi Studio", "email": "hi@kemboi.dev", "phone": "0700000000",
            "kra_pin": "A000000000Z", "kes_per_usd": "130.5",
            "show_mpesa": "on", "paypal_email": "kemboimichael52@gmail.com",
        })
        self.assertEqual(resp.status_code, 302)
        biz = BusinessSettings.load()
        self.assertEqual(biz.business_name, "Kemboi Studio")
        self.assertEqual(biz.kes_per_usd, Decimal("130.5000"))
        self.assertTrue(biz.show_mpesa)
        self.assertFalse(biz.show_paypal)  # unticked checkbox means off

    def test_owner_pages_live_under_majembe(self):
        self.client.logout()
        self.assertEqual(self.client.get("/majembe/").status_code, 302)
        self.client.force_login(self.user)
        self.assertEqual(self.client.get("/majembe/").status_code, 200)
        self.assertEqual(self.client.get("/").status_code, 404)  # main domain shows nothing

    def test_recording_paypal_payment_marks_paid_once(self):
        inv = self.make_invoice(lines=(("Website", "1", "1290"),))
        url = reverse("invoice_record_paypal", args=[inv.pk])
        self.client.post(url, {"transaction_id": "PP-ABC123", "amount": "10.00"})
        inv.refresh_from_db()
        self.assertEqual(inv.status, Invoice.Status.PAID)
        self.assertEqual(inv.receipts.get().currency, "USD")
        self.assertEqual(inv.receipts.get().transaction_code, "PP-ABC123")
        # The same PayPal transaction must not create a second receipt.
        self.client.post(url, {"transaction_id": "PP-ABC123", "amount": "10.00"})
        self.assertEqual(inv.receipts.count(), 1)

    def test_recording_paypal_rejects_bad_amount(self):
        inv = self.make_invoice()
        self.client.post(reverse("invoice_record_paypal", args=[inv.pk]), {"transaction_id": "X", "amount": "abc"})
        inv.refresh_from_db()
        self.assertEqual(inv.status, Invoice.Status.UNPAID)


@override_settings(**TEST_OVERRIDES)
class PublicPageTests(InvoiceTestBase):
    def test_public_page_shows_invoice_without_login(self):
        inv = self.make_invoice(lines=(("Website", "1", "1500"),))
        resp = self.client.get(reverse("public_invoice", args=[inv.public_token]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "INV-0001")
        self.assertContains(resp, "Balance due")

    def test_brand_logo_placeholder_until_official_file_exists(self):
        from unittest import mock
        inv = self.make_invoice()
        url = reverse("public_invoice", args=[inv.public_token])
        with mock.patch("invoicing.context_processors.finders.find", return_value=None):
            resp = self.client.get(url)
        self.assertContains(resp, "Lipa na M-Pesa")
        with mock.patch("invoicing.context_processors.finders.find", return_value="/x/mpesa.svg"):
            resp = self.client.get(url)
        self.assertContains(resp, 'class="brand-logo"')
        self.assertContains(resp, "img/mpesa-trimmed.png")
        self.assertNotContains(resp, '<span class="logo-ph">Lipa na M-Pesa</span>')

    def test_owner_can_hide_each_payment_option(self):
        inv = self.make_invoice()
        url = reverse("public_invoice", args=[inv.public_token])
        biz = BusinessSettings.load()
        biz.show_mpesa = False
        biz.show_paypal = False
        biz.save()
        resp = self.client.get(url)
        self.assertNotContains(resp, "Pay with")
        self.assertContains(resp, "Online payment is not set up yet")

    def test_paypal_shows_owner_email_to_copy(self):
        inv = self.make_invoice()
        resp = self.client.get(reverse("public_invoice", args=[inv.public_token]))
        self.assertContains(resp, 'id="paypal-email"')
        self.assertContains(resp, "kemboimichael52@gmail.com")
        self.assertContains(resp, f"<strong>{inv.number}</strong>")

    def test_unknown_token_is_404(self):
        self.make_invoice()
        resp = self.client.get(reverse("public_invoice", args=["not-a-real-token"]))
        self.assertEqual(resp.status_code, 404)

    def test_paid_page_hides_payment_and_offers_receipt(self):
        inv = self.make_invoice()
        self.pay(inv)
        resp = self.client.get(reverse("public_invoice", args=[inv.public_token]))
        self.assertContains(resp, "Thank you. This invoice has been paid.")
        self.assertNotContains(resp, 'name="phone"')

    def test_public_invoice_does_not_leak_owner_pages(self):
        inv = self.make_invoice()
        resp = self.client.get(reverse("public_invoice", args=[inv.public_token]))
        self.assertNotContains(resp, reverse("invoice_list"))


class DocumentTests(InvoiceTestBase):
    def test_invoice_and_receipt_templates_render(self):
        from django.template.loader import render_to_string
        from invoicing import documents
        from payments.models import PaymentAttempt

        inv = self.make_invoice(lines=(("Hosting", "12", "250"),), tax="16", discount="50")
        html = render_to_string("invoicing/_document.html", documents.invoice_context(inv))
        self.assertIn("Invoice", html)
        self.assertIn("INV-0001", html)
        self.assertIn("3,430.00", html)  # 3000 + 16% tax - 50 discount... rendered with intcomma
        self.assertIn("Authorised signature", html)

        receipt = self.pay(inv)
        html = render_to_string("invoicing/_document.html", documents.receipt_context(receipt))
        self.assertIn("RCT-0001", html)
        self.assertIn("PAID", html)
        self.assertIn("TRD2W8SH4", html)

    def test_pdf_is_produced_when_weasyprint_is_available(self):
        try:
            import weasyprint  # noqa: F401
        except OSError:
            self.skipTest("WeasyPrint system libraries (Pango/GTK) are not installed on this machine.")
        from invoicing import documents
        inv = self.make_invoice()
        pdf = documents.invoice_pdf(inv)
        self.assertTrue(pdf.startswith(b"%PDF"))


class BusinessSettingsTests(TestCase):
    def test_singleton(self):
        a = BusinessSettings.load()
        b = BusinessSettings.load()
        self.assertEqual(a.pk, 1)
        self.assertEqual(b.pk, 1)
        self.assertEqual(BusinessSettings.objects.count(), 1)


@override_settings(**TEST_OVERRIDES)
class PartialPaymentTests(InvoiceTestBase):
    def test_partial_payments_add_up_then_mark_paid(self):
        inv = self.make_invoice(lines=(("Website", "1", "1000"),))  # total 1000
        self.pay(inv, "400")
        inv.refresh_from_db()
        self.assertEqual(inv.status, Invoice.Status.PARTIAL)
        self.assertEqual(inv.balance_due, Decimal("600.00"))
        self.assertEqual(inv.receipts.count(), 1)
        self.pay(inv, "600")
        inv.refresh_from_db()
        self.assertEqual(inv.status, Invoice.Status.PAID)
        self.assertEqual(inv.balance_due, Decimal("0.00"))
        self.assertEqual(inv.receipts.count(), 2)
        self.assertIsNotNone(inv.paid_at)

    def test_each_receipt_records_the_balance_left(self):
        inv = self.make_invoice(lines=(("Website", "1", "1000"),))
        first = self.pay(inv, "250")
        second = self.pay(inv, "250")
        self.assertEqual(first.balance, Decimal("750.00"))
        self.assertEqual(second.balance, Decimal("500.00"))
        self.assertNotEqual(first.number, second.number)

    def test_part_paid_invoice_is_locked_against_edits(self):
        inv = self.make_invoice(lines=(("Website", "1", "1000"),))
        self.pay(inv, "100")
        inv.refresh_from_db()
        self.assertTrue(inv.is_locked())
        inv.notes = "changed"
        with self.assertRaises(ValidationError):
            inv.save()

    def test_overdue_part_paid_invoice_stays_part_paid_when_due_date_moves_back(self):
        inv = self.make_invoice(lines=(("Website", "1", "1000"),), due_days=-5)
        Invoice.objects.sync_overdue()
        inv.refresh_from_db()
        self.assertEqual(inv.status, Invoice.Status.OVERDUE)
        self.pay(inv, "100")
        inv.refresh_from_db()
        self.assertEqual(inv.status, Invoice.Status.OVERDUE)  # still past due with money owed
        Invoice.objects.filter(pk=inv.pk).update(due_date=timezone.localdate() + timedelta(days=3))
        inv.refresh_from_db()
        Invoice.objects.sync_overdue()
        inv.refresh_from_db()
        self.assertEqual(inv.status, Invoice.Status.PARTIAL)
