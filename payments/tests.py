import json
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.test import Client as TestClient, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from invoicing.models import BusinessSettings, Client, Invoice, LineItem, Receipt

from . import services
from .models import PaymentAttempt

PAYHERO = {
    "BASE_URL": "https://backend.example.test",
    "BASIC_AUTH": "dGVzdDp0ZXN0",
    "CHANNEL_ID": "133",
    "CALLBACK_SECRET": "s3cret-callback",
    "TIMEOUT": 5,
}
PAYPAL = {"MODE": "sandbox", "CLIENT_ID": "id", "CLIENT_SECRET": "secret", "WEBHOOK_ID": "WH-1", "TIMEOUT": 5}
OVERRIDES = dict(SECURE_SSL_REDIRECT=False, SITE_URL="https://billing.example.test", PAYHERO=PAYHERO, PAYPAL=PAYPAL)


@override_settings(**OVERRIDES)
class PaymentTestBase(TestCase):
    def setUp(self):
        self.client_obj = Client.objects.create(name="Acme Ltd", email="ap@acme.test", phone="0712345678")
        biz = BusinessSettings.load()
        biz.kes_per_usd = Decimal("129.0000")
        biz.save()
        self.invoice = self.make_invoice(total_kes="1500.00")

    def make_invoice(self, total_kes):
        today = timezone.localdate()
        inv = Invoice.objects.create(client=self.client_obj, issue_date=today,
                                     due_date=today + timedelta(days=7), status=Invoice.Status.UNPAID)
        LineItem.objects.create(invoice=inv, description="Service", quantity=Decimal("1"),
                                unit_price=Decimal(total_kes))
        inv.recalculate_totals()
        inv.refresh_from_db()
        return inv

    def start_mpesa(self, phone="0712345678"):
        ref = f"REF-{PaymentAttempt.objects.count() + 1}-{timezone.now().timestamp():.0f}"
        ok = {"success": True, "status": "QUEUED", "reference": ref, "CheckoutRequestID": "ws_1"}
        with mock.patch("payments.payhero.initiate_stk_push", return_value=ok) as push:
            services.start_mpesa(self.invoice, phone)
        attempt = PaymentAttempt.objects.latest("id")
        return attempt, push

    def callback(self, attempt, secret=None, **extra):
        body = {"external_reference": attempt.external_reference, "reference": attempt.provider_reference,
                "status": "SUCCESS"}
        body.update(extra)
        url = reverse("payhero_callback")
        url += f"?secret={secret if secret is not None else PAYHERO['CALLBACK_SECRET']}"
        return self.client.post(url, data=json.dumps(body), content_type="application/json")

    def status_says(self, data):
        return mock.patch("payments.payhero.transaction_status", return_value=data)


class MpesaTests(PaymentTestBase):
    def test_stk_push_uses_server_amount_and_unique_reference(self):
        attempt, push = self.start_mpesa()
        payload_kwargs = push.call_args.kwargs
        self.assertEqual(payload_kwargs["amount"], Decimal("1500"))
        self.assertEqual(payload_kwargs["phone_number"], "0712345678")
        self.assertEqual(payload_kwargs["external_reference"], attempt.external_reference)
        self.assertIn("secret=s3cret-callback", payload_kwargs["callback_url"])
        self.assertTrue(attempt.provider_reference.startswith("REF-"))
        self.assertEqual(attempt.status, PaymentAttempt.Status.PENDING)
        self.assertEqual(len(attempt.external_reference), 32)

    def test_fractional_totals_round_up_to_whole_shillings(self):
        self.invoice = self.make_invoice(total_kes="1500.50")
        attempt, push = self.start_mpesa()
        self.assertEqual(push.call_args.kwargs["amount"], Decimal("1501"))

    def test_bad_phone_is_rejected_without_api_call(self):
        with mock.patch("payments.payhero.initiate_stk_push") as push:
            with self.assertRaises(services.PaymentError):
                services.start_mpesa(self.invoice, "12345")
        push.assert_not_called()

    def test_pending_attempt_blocks_a_second_prompt(self):
        self.start_mpesa()
        with self.status_says({"success": True, "status": "QUEUED"}):
            with self.assertRaises(services.PaymentError):
                services.start_mpesa(self.invoice, "0712345678")

    def test_failed_attempt_allows_retry_with_new_reference(self):
        first, _ = self.start_mpesa()
        with self.status_says({"success": True, "status": "FAILED"}):
            services.check_mpesa(first)
        first.refresh_from_db()
        self.assertEqual(first.status, PaymentAttempt.Status.FAILED)
        second, _ = self.start_mpesa()
        self.assertNotEqual(first.external_reference, second.external_reference)

    def test_callback_alone_does_not_confirm_payment(self):
        attempt, _ = self.start_mpesa()
        with self.status_says({"success": True, "status": "QUEUED"}) as status:
            resp = self.callback(attempt)
        self.assertEqual(resp.status_code, 200)
        status.assert_called_once()  # confirmed by the status API, not by the body
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, Invoice.Status.UNPAID)
        self.assertFalse(Receipt.objects.exists())

    def test_success_creates_one_receipt_and_marks_paid(self):
        attempt, _ = self.start_mpesa()
        status = {"success": True, "status": "SUCCESS", "amount": 1500, "external_reference": attempt.external_reference,
                  "mpesa_receipt_number": "QWE123RTYZ"}
        with self.status_says(status):
            self.callback(attempt)
            self.callback(attempt)  # duplicate callback
            services.check_mpesa(attempt)  # and a manual status check
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, Invoice.Status.PAID)
        self.assertIsNotNone(self.invoice.paid_at)
        self.assertEqual(Receipt.objects.count(), 1)
        receipt = Receipt.objects.get()
        self.assertEqual(receipt.number, "RCT-0001")
        self.assertEqual(receipt.transaction_code, "QWE123RTYZ")
        self.assertEqual(receipt.amount, Decimal("1500"))
        self.assertEqual(receipt.balance, Decimal("0.00"))
        self.assertEqual(receipt.method, "M-Pesa")

    def test_underpayment_is_not_accepted(self):
        attempt, _ = self.start_mpesa()
        with self.status_says({"success": True, "status": "SUCCESS", "amount": 100,
                               "external_reference": attempt.external_reference}):
            services.check_mpesa(attempt)
        attempt.refresh_from_db()
        self.invoice.refresh_from_db()
        self.assertEqual(attempt.status, PaymentAttempt.Status.FAILED)
        self.assertEqual(self.invoice.status, Invoice.Status.UNPAID)
        self.assertFalse(Receipt.objects.exists())

    def test_success_without_amount_is_not_confirmed(self):
        attempt, _ = self.start_mpesa()
        with self.status_says({"success": True, "status": "SUCCESS"}):
            services.check_mpesa(attempt)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, Invoice.Status.UNPAID)

    def test_status_for_another_reference_is_ignored(self):
        attempt, _ = self.start_mpesa()
        with self.status_says({"success": True, "status": "SUCCESS", "amount": 1500,
                               "external_reference": "someone-else"}):
            services.check_mpesa(attempt)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, Invoice.Status.UNPAID)

    def test_callback_rejects_missing_or_wrong_secret(self):
        attempt, _ = self.start_mpesa()
        self.assertEqual(self.callback(attempt, secret="").status_code, 403)
        self.assertEqual(self.callback(attempt, secret="guess").status_code, 403)
        self.assertEqual(self.callback(attempt, secret="guess").status_code, 403)

    def test_callback_rejects_invalid_json(self):
        url = reverse("payhero_callback") + f"?secret={PAYHERO['CALLBACK_SECRET']}"
        resp = self.client.post(url, data="not json", content_type="application/json")
        self.assertEqual(resp.status_code, 400)

    def test_unknown_callback_reference_is_harmless(self):
        url = reverse("payhero_callback") + f"?secret={PAYHERO['CALLBACK_SECRET']}"
        resp = self.client.post(url, data=json.dumps({"external_reference": "nope"}),
                                content_type="application/json")
        self.assertEqual(resp.status_code, 200)

    def test_attempt_status_endpoint_confirms_and_reports_paid(self):
        attempt, _ = self.start_mpesa()
        url = reverse("attempt_status", args=[self.invoice.public_token, attempt.pk])
        with self.status_says({"success": True, "status": "SUCCESS", "amount": 1500,
                               "external_reference": attempt.external_reference}):
            data = self.client.get(url).json()
        self.assertTrue(data["invoice_paid"])
        self.assertEqual(data["status"], "succeeded")

    def test_draft_invoice_cannot_start_payment(self):
        self.invoice.status = Invoice.Status.DRAFT
        self.invoice.save()
        resp = self.client.post(reverse("mpesa_start", args=[self.invoice.public_token]), {"phone": "0712345678"})
        self.assertEqual(resp.status_code, 404)
        self.assertFalse(PaymentAttempt.objects.exists())


class PayPalTests(PaymentTestBase):
    def order(self, status="COMPLETED", value="100.00", currency="USD", ref=None, capture_status="COMPLETED"):
        return {
            "id": "ORDER-1",
            "status": status,
            "purchase_units": [{
                "custom_id": ref,
                "payments": {"captures": [{"id": "CAP-1", "status": capture_status,
                                           "amount": {"value": value, "currency_code": currency}}]},
            }],
        }

    def start(self):
        order = {"id": "ORDER-1", "status": "CREATED",
                 "links": [{"rel": "payer-action", "href": "https://www.sandbox.paypal.com/checkout?token=ORDER-1"}]}
        with mock.patch("payments.paypal.create_order", return_value=order) as create:
            url = services.start_paypal(self.invoice)
        attempt = PaymentAttempt.objects.latest("id")
        return attempt, url, create

    def test_quote_converts_kes_to_usd_at_settings_rate(self):
        quote = services.usd_quote(self.invoice)
        self.assertEqual(quote["amount"], Decimal("11.63"))  # 1500 / 129 = 11.627...
        self.assertEqual(quote["rate"], Decimal("129.0000"))

    def test_start_creates_order_for_usd_amount_and_redirects(self):
        attempt, url, create = self.start()
        self.assertEqual(url, "https://www.sandbox.paypal.com/checkout?token=ORDER-1")
        self.assertEqual(create.call_args.kwargs["value"], Decimal("11.63"))
        self.assertEqual(create.call_args.kwargs["custom_id"], attempt.external_reference)
        self.assertEqual(attempt.provider_reference, "ORDER-1")
        self.assertEqual(attempt.currency, "USD")

    def test_sync_captures_approved_order_and_pays_once(self):
        attempt, _, _ = self.start()
        approved = {"id": "ORDER-1", "status": "APPROVED"}
        completed = self.order(ref=attempt.external_reference, value="11.63")
        with mock.patch("payments.paypal.get_order", return_value=approved), \
                mock.patch("payments.paypal.capture_order", return_value=completed) as capture:
            services.sync_paypal_order("ORDER-1")
            services.sync_paypal_order("ORDER-1")  # webhook after return page
        capture.assert_called_once()
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, Invoice.Status.PAID)
        self.assertEqual(Receipt.objects.count(), 1)
        receipt = Receipt.objects.get()
        self.assertEqual(receipt.currency, "USD")
        self.assertEqual(receipt.amount, Decimal("11.63"))
        self.assertEqual(receipt.amount_kes, Decimal("1500.00"))
        self.assertEqual(receipt.transaction_code, "CAP-1")

    def test_captured_amount_mismatch_is_rejected(self):
        attempt, _, _ = self.start()
        wrong = self.order(ref=attempt.external_reference, value="1.00")
        with mock.patch("payments.paypal.get_order", return_value=wrong):
            services.sync_paypal_order("ORDER-1")
        attempt.refresh_from_db()
        self.invoice.refresh_from_db()
        self.assertEqual(attempt.status, PaymentAttempt.Status.FAILED)
        self.assertEqual(self.invoice.status, Invoice.Status.UNPAID)
        self.assertFalse(Receipt.objects.exists())

    def test_order_reference_mismatch_is_rejected(self):
        attempt, _, _ = self.start()
        with mock.patch("payments.paypal.get_order",
                        return_value=self.order(ref="someone-else", value="11.63")):
            services.sync_paypal_order("ORDER-1")
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, Invoice.Status.UNPAID)

    def test_pending_capture_does_not_mark_paid(self):
        attempt, _, _ = self.start()
        with mock.patch("payments.paypal.get_order",
                        return_value=self.order(ref=attempt.external_reference, value="11.63",
                                                capture_status="PENDING")):
            services.sync_paypal_order("ORDER-1")
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, Invoice.Status.UNPAID)

    def test_webhook_with_bad_signature_is_refused(self):
        self.start()
        event = {"event_type": "PAYMENT.CAPTURE.COMPLETED", "resource": {}}
        with mock.patch("payments.paypal.verify_webhook_signature", return_value=False), \
                mock.patch("payments.services.sync_paypal_order") as sync:
            resp = self.client.post(reverse("paypal_webhook"), data=json.dumps(event),
                                    content_type="application/json")
        self.assertEqual(resp.status_code, 403)
        sync.assert_not_called()

    def test_webhook_with_valid_signature_syncs_order(self):
        attempt, _, _ = self.start()
        event = {"event_type": "PAYMENT.CAPTURE.COMPLETED",
                 "resource": {"id": "CAP-1", "supplementary_data": {"related_ids": {"order_id": "ORDER-1"}}}}
        completed = self.order(ref=attempt.external_reference, value="11.63")
        with mock.patch("payments.paypal.verify_webhook_signature", return_value=True), \
                mock.patch("payments.paypal.get_order", return_value=completed):
            resp = self.client.post(reverse("paypal_webhook"), data=json.dumps(event),
                                    content_type="application/json")
        self.assertEqual(resp.status_code, 200)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, Invoice.Status.PAID)

    def test_return_page_confirms_payment(self):
        attempt, _, _ = self.start()
        completed = self.order(ref=attempt.external_reference, value="11.63")
        with mock.patch("payments.paypal.get_order", return_value={"id": "ORDER-1", "status": "APPROVED"}), \
                mock.patch("payments.paypal.capture_order", return_value=completed):
            resp = self.client.get(reverse("paypal_return", args=[self.invoice.public_token]),
                                   {"token": "ORDER-1", "PayerID": "x"}, follow=True)
        self.assertContains(resp, "Payment received. Thank you.")
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, Invoice.Status.PAID)

    def test_start_is_refused_when_rate_missing(self):
        biz = BusinessSettings.load()
        biz.kes_per_usd = Decimal("0")
        biz.save()
        with self.assertRaises(services.PaymentError):
            services.start_paypal(self.invoice)


class MpesaCodeTests(TestCase):
    def test_receipt_code_is_the_mpesa_code_not_payhero_reference(self):
        from payments.services import extract_mpesa_code
        raw = {"status": "SUCCESS", "reference": "E8UWT7CLUW", "external_reference": "a" * 32,
               "mpesa_receipt_number": "QWE123RTYZ"}
        self.assertEqual(extract_mpesa_code(raw), "QWE123RTYZ")

    def test_payhero_reference_alone_is_not_used(self):
        from payments.services import extract_mpesa_code
        self.assertEqual(extract_mpesa_code({"status": "SUCCESS", "reference": "E8UWT7CLUW"}), "")

    def test_long_random_codes_are_ignored(self):
        from payments.services import extract_mpesa_code
        self.assertEqual(extract_mpesa_code({"CheckoutRequestID": "ws_CO_15012024164321519708344109"}), "")

    def test_nine_character_mpesa_code_is_found(self):
        from payments.services import extract_mpesa_code
        self.assertEqual(extract_mpesa_code({"some_new_field": "TRD2W8SH4"}), "TRD2W8SH4")


class ReceiptEmailTests(PaymentTestBase):
    def test_receipt_email_sent_once_with_link(self):
        from django.core import mail

        self.client_obj.email = "ap@acme.test"
        self.client_obj.save()
        attempt, _ = self.start_mpesa()
        with self.captureOnCommitCallbacks(execute=True), \
                self.status_says({"success": True, "status": "SUCCESS", "amount": 1500,
                                  "external_reference": attempt.external_reference}):
            services.check_mpesa(attempt)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("/receipts/", mail.outbox[0].body)
        receipt = Receipt.objects.get()
        self.assertIsNotNone(receipt.email_sent_at)
        services.send_receipt_email(receipt.pk)
        self.assertEqual(len(mail.outbox), 1)


@override_settings(SECURE_SSL_REDIRECT=False, CSRF_COOKIE_SECURE=True)
class HttpsCsrfTests(PaymentTestBase):
    """Regression: over HTTPS a POST needs an Origin or Referer header. no-referrer removed the Referer."""

    def setUp(self):
        super().setUp()
        # enforce_csrf_checks must be set on the client; passing it to post() is silently ignored.
        self.client = TestClient(enforce_csrf_checks=True)

    def _token_and_url(self):
        url = reverse("public_invoice", args=[self.invoice.public_token])
        page = self.client.get(url, secure=True)
        token = page.cookies["csrftoken"].value if "csrftoken" in page.cookies else self.client.cookies["csrftoken"].value
        return url, token

    def test_pay_post_over_https_with_referer_is_accepted(self):
        url, token = self._token_and_url()
        resp = self.client.post(reverse("mpesa_start", args=[self.invoice.public_token]),
                                {"phone": "12", "csrfmiddlewaretoken": token},
                                secure=True, HTTP_REFERER="https://testserver" + url)
        self.assertEqual(resp.status_code, 302)  # bad phone -> redirect back with a message, not a 403

    def test_pay_post_without_referer_shows_custom_page(self):
        _, token = self._token_and_url()
        resp = self.client.post(reverse("mpesa_start", args=[self.invoice.public_token]),
                                {"phone": "0712345678", "csrfmiddlewaretoken": token},
                                secure=True)
        self.assertEqual(resp.status_code, 403)
        self.assertContains(resp, "This form has expired", status_code=403)
        self.assertNotContains(resp, "CSRF verification failed", status_code=403)

    def test_public_page_does_not_suppress_referer(self):
        url = reverse("public_invoice", args=[self.invoice.public_token])
        self.assertNotContains(self.client.get(url), "no-referrer")


class ErrorPageTests(PaymentTestBase):
    def test_unknown_page_gets_custom_404(self):
        resp = self.client.get("/no/such/page/")
        self.assertEqual(resp.status_code, 404)
        self.assertContains(resp, "Page not found", status_code=404)
        self.assertNotContains(resp, "Not Found", status_code=404)


class SecurityHeaderTests(TestCase):
    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_public_pages_are_not_indexed(self):
        inv = Invoice.objects.create(client=Client.objects.create(name="X"), issue_date=timezone.localdate(),
                                     due_date=timezone.localdate(), status=Invoice.Status.UNPAID)
        resp = self.client.get(reverse("public_invoice", args=[inv.public_token]))
        self.assertIn(b'name="robots"', resp.content)


class PartialPaymentRuleTests(TestCase):
    def setUp(self):
        from invoicing.models import Client, Invoice, LineItem, BusinessSettings
        BusinessSettings.load()
        self.client_obj = Client.objects.create(name="Acme Ltd", email="ap@acme.test", phone="0712345678")
        self.invoice = Invoice(client=self.client_obj, status=Invoice.Status.UNPAID,
                               issue_date=timezone.localdate(), due_date=timezone.localdate())
        self.invoice.save()
        LineItem.objects.create(invoice=self.invoice, description="Website", quantity=Decimal("1"),
                                unit_price=Decimal("1000"), position=0)
        self.invoice.recalculate_totals()
        self.invoice.refresh_from_db()

    def test_parse_amount_accepts_whole_shillings_within_balance(self):
        self.assertEqual(services.parse_mpesa_amount("5,000", Decimal("12900")), Decimal("5000"))
        self.assertEqual(services.parse_mpesa_amount(" 250 ", Decimal("12900")), Decimal("250"))
        self.assertEqual(services.parse_mpesa_amount("", Decimal("12900")), Decimal("12900"))

    def test_parse_amount_rejects_bad_or_too_large_values(self):
        for bad in ["abc", "12.5", "0", "20000"]:
            with self.assertRaises(services.PaymentError, msg=bad):
                services.parse_mpesa_amount(bad, Decimal("12900"))

    def test_start_mpesa_refuses_more_than_the_balance(self):
        with self.assertRaises(services.PaymentError):
            services.start_mpesa(self.invoice, "0712345678", "5000")  # balance is 1000 here

    def test_payment_larger_than_balance_is_held_for_review(self):
        attempt = PaymentAttempt.objects.create(
            invoice=self.invoice, method="mpesa", currency="KES",
            amount=Decimal("1500"), kes_amount=Decimal("1500"),
        )
        receipt = services.finalize_payment(attempt.pk, amount_charged=Decimal("1500"), currency="KES",
                                            transaction_code="TRD2W8SH4", raw={})
        self.assertIsNone(receipt)
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, PaymentAttempt.Status.FAILED)
        self.assertEqual(self.invoice.receipts.count(), 0)


class MpesaCodeRegressionTests(TestCase):
    def test_phone_number_is_never_the_receipt_code(self):
        from payments.services import extract_mpesa_code
        self.assertEqual(extract_mpesa_code({"status": "SUCCESS", "phone_number": "0712345678"}), "")
        self.assertEqual(extract_mpesa_code({"msisdn": "254712345678", "user_phone": "0712345678"}), "")

    def test_all_digit_ten_character_value_is_not_a_code(self):
        from payments.services import extract_mpesa_code
        self.assertEqual(extract_mpesa_code({"amount": "0712345678"}), "")

    def test_code_nested_inside_the_response_is_found(self):
        from payments.services import extract_mpesa_code
        raw = {"status": "SUCCESS", "data": {"Body": {"MpesaReceiptNumber": "TRD2W8SH4", "PhoneNumber": "254712345678"}}}
        self.assertEqual(extract_mpesa_code(raw), "TRD2W8SH4")

    def test_phone_is_ignored_even_when_a_code_is_present(self):
        from payments.services import extract_mpesa_code
        raw = {"phone": "0712345678", "mpesa_receipt": "QWE123RTYZ"}
        self.assertEqual(extract_mpesa_code(raw), "QWE123RTYZ")
