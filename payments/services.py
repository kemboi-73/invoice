"""Payment rules. Callbacks and webhooks are only signals; money is confirmed here with the provider APIs.

Rules enforced here:
- Amounts are computed on the server from the invoice total. Browser input is never trusted.
- M-Pesa is confirmed only when transaction-status returns SUCCESS and the paid amount covers the amount the client asked to pay.
- A payment can be any amount up to the balance still due. Each verified payment gets its own receipt.
- PayPal is confirmed only when the order is COMPLETED, its capture is COMPLETED, and the captured USD amount matches.
- A receipt and a PAID status are written once, under row locks, so duplicate callbacks cannot double-create.
"""

import logging
import re
from datetime import timedelta
from decimal import ROUND_CEILING, Decimal

from django.conf import settings
from django.core.mail import EmailMessage
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from invoicing import documents
from invoicing.models import BusinessSettings, Invoice, Receipt, money
from invoicing.utils import normalise_ke_phone

from . import payhero, paypal
from .models import PaymentAttempt

logger = logging.getLogger("payments")

# A pending M-Pesa prompt that is still unconfirmed after this long is treated as timed out, so the client can retry.
MPESA_TIMEOUT = timedelta(minutes=10)

# M-Pesa receipt codes are 9 or 10 uppercase letters and digits, e.g. TRD2W8SH4.
MPESA_CODE_RE = re.compile(r"^[A-Z0-9]{9,10}$")
# PayHero's own reference uses the same shape, so it is never used as the M-Pesa code.
NOT_A_RECEIPT_KEYS = {"reference", "external_reference", "CheckoutRequestID", "MerchantRequestID"}
PREFERRED_CODE_KEYS = ("mpesareceiptnumber", "mpesa_receipt_number", "mpesa_receipt", "receipt_number", "mpesa_code", "transaction_code")


def _walk(obj):
    """Yield (key, value) for every value in a nested dict/list structure."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield str(key), value
            yield from _walk(value)
    elif isinstance(obj, list):
        for item in obj:
            yield from _walk(item)


def _is_excluded_key(key):
    lowered = key.lower()
    if any(lowered == k.lower() for k in NOT_A_RECEIPT_KEYS):
        return True
    # Phone numbers and account names must never become a receipt code.
    return any(word in lowered for word in ("phone", "msisdn", "mobile", "customer", "account"))


def extract_mpesa_code(raw):
    """Return the M-Pesa receipt code (e.g. TRD2W8SH4) from a PayHero response, or "" if it is not there.

    A real M-Pesa code is 9-10 letters and digits and always contains at least one letter.
    That rules out phone numbers (all digits) and long random IDs.
    """
    preferred = {k.lower(): rank for rank, k in enumerate(PREFERRED_CODE_KEYS)}
    best = None  # (rank, code)
    for key, value in _walk(raw):
        if not isinstance(value, str) or _is_excluded_key(key):
            continue
        code = value.strip().upper()
        if not MPESA_CODE_RE.match(code) or not re.search(r"[A-Z]", code):
            continue
        rank = preferred.get(key.lower(), len(preferred))
        if best is None or rank < best[0]:
            best = (rank, code)
    return best[1] if best else ""
OPEN_STATUSES = (Invoice.Status.UNPAID, Invoice.Status.PARTIAL, Invoice.Status.OVERDUE)
# M-Pesa takes whole shillings, so a payment can run up to KES 1 past the balance; the extra is not credited.
CREDIT_TOLERANCE = Decimal("1.00")


class PaymentError(Exception):
    """Message is safe to show to the client."""


# --- configuration & quotes ---------------------------------------------------------

def payhero_configured():
    cfg = settings.PAYHERO
    return bool(cfg.get("BASIC_AUTH") and cfg.get("CHANNEL_ID") and cfg.get("CALLBACK_SECRET"))


def paypal_configured():
    cfg = settings.PAYPAL
    return bool(cfg.get("CLIENT_ID") and cfg.get("CLIENT_SECRET"))


def payable(invoice):
    return invoice.status in OPEN_STATUSES and invoice.balance_due > 0


def usd_quote(invoice):
    """KES balance to USD at the owner's rate from Settings. Returns None if no usable rate."""
    rate = BusinessSettings.load().kes_per_usd
    balance = invoice.balance_due
    if not rate or rate <= 0 or balance <= 0:
        return None
    return {"amount": money(balance / rate), "rate": rate}


def mpesa_amount(invoice):
    """The most a client can pay by M-Pesa: the balance, rounded up to whole shillings."""
    return Decimal(invoice.balance_due).to_integral_value(rounding=ROUND_CEILING)


def parse_mpesa_amount(raw, maximum):
    """Turn the client's typed amount into whole shillings between 1 and the balance. Blank means the full balance."""
    text = (raw or "").replace(",", "").replace(" ", "").strip()
    if not text:
        return maximum
    if not text.isdigit():
        raise PaymentError("Enter the amount in whole shillings, for example 5000.")
    amount = Decimal(int(text))
    if amount < 1:
        raise PaymentError("Enter at least KES 1.")
    if amount > maximum:
        raise PaymentError(f"The balance due is KES {maximum:,.0f}. You can pay up to that amount.")
    return amount


def latest_pending_attempt(invoice):
    return invoice.attempts.filter(status=PaymentAttempt.Status.PENDING).first()


def active_attempt(invoice):
    """A pending attempt from the last 30 minutes. Used to block edits while money may be in flight."""
    return invoice.attempts.filter(
        status=PaymentAttempt.Status.PENDING,
        created_at__gte=timezone.now() - timedelta(minutes=30),
    ).first()


def last_failed_attempt(invoice):
    return invoice.attempts.filter(
        status__in=[PaymentAttempt.Status.FAILED, PaymentAttempt.Status.CANCELLED]
    ).first()


def payhero_callback_url():
    secret = settings.PAYHERO.get("CALLBACK_SECRET", "")
    return settings.SITE_URL + reverse("payhero_callback") + f"?secret={secret}"


# --- M-Pesa (PayHero) -----------------------------------------------------------------

def _mark_failed(attempt, reason, raw=None):
    attempt.status = PaymentAttempt.Status.FAILED
    attempt.failure_reason = reason[:255]
    if raw is not None:
        attempt.raw_response = raw
    attempt.save(update_fields=["status", "failure_reason", "raw_response", "updated_at"])
    logger.warning("Attempt %s failed: %s", attempt.external_reference, reason)


def start_mpesa(invoice, phone_raw, amount_raw=""):
    if not payhero_configured():
        raise PaymentError("M-Pesa payments are not set up yet.")
    if not payable(invoice):
        raise PaymentError("This invoice is not open for payment.")
    phone_intl = normalise_ke_phone(phone_raw)
    if not phone_intl:
        raise PaymentError("Enter a valid Safaricom number, for example 0712 345 678.")
    phone_local = "0" + phone_intl[3:]
    amount = parse_mpesa_amount(amount_raw, mpesa_amount(invoice))

    # Settle any earlier M-Pesa attempt first, so a late success is recorded before we allow a retry.
    for old in invoice.attempts.filter(method=PaymentAttempt.Method.MPESA, status=PaymentAttempt.Status.PENDING):
        check_mpesa(old)

    with transaction.atomic():
        locked = Invoice.objects.select_for_update().get(pk=invoice.pk)
        if not payable(locked):
            raise PaymentError("This invoice has just been paid or is no longer open.")
        for old in locked.attempts.filter(method=PaymentAttempt.Method.MPESA, status=PaymentAttempt.Status.PENDING):
            if timezone.now() - old.created_at < MPESA_TIMEOUT:
                raise PaymentError("A payment is already waiting for confirmation. Check its status first.")
            _mark_failed(old, "Timed out waiting for M-Pesa confirmation")
        amount = parse_mpesa_amount(amount_raw, mpesa_amount(locked))
        attempt = PaymentAttempt.objects.create(
            invoice=locked,
            method=PaymentAttempt.Method.MPESA,
            currency="KES",
            amount=amount,
            kes_amount=amount,
            phone_number=phone_local,
        )

    try:
        data = payhero.initiate_stk_push(
            amount=attempt.amount,
            phone_number=phone_local,
            external_reference=attempt.external_reference,
            callback_url=payhero_callback_url(),
            customer_name=invoice.client.name,
        )
    except payhero.PayHeroError as exc:
        logger.error("STK push failed for %s: %s", attempt.external_reference, exc)
        _mark_failed(attempt, "Could not send the M-Pesa prompt")
        raise PaymentError("We could not send the M-Pesa prompt. Check the number and try again.") from exc

    attempt.provider_reference = str(data["reference"])
    attempt.raw_response = data
    attempt.save(update_fields=["provider_reference", "raw_response", "updated_at"])
    return attempt


def check_mpesa(attempt):
    """Ask PayHero for the authoritative status. Only SUCCESS (with the amount covered) confirms payment."""
    if attempt.status == PaymentAttempt.Status.SUCCEEDED or not attempt.provider_reference:
        return attempt
    try:
        data = payhero.transaction_status(attempt.provider_reference)
    except payhero.PayHeroError as exc:
        logger.warning("Status check failed for %s: %s", attempt.external_reference, exc)
        return attempt

    ext = data.get("external_reference")
    if ext and ext != attempt.external_reference:
        logger.error("PayHero status external_reference mismatch for %s", attempt.external_reference)
        return attempt

    status = str(data.get("status", "")).upper()
    if status == "SUCCESS":
        raw_amount = data.get("amount")
        if raw_amount is None:
            # Never confirm money we cannot verify. The owner can check PayHero and confirm by hand.
            logger.error("PayHero reported SUCCESS without an amount for %s", attempt.external_reference)
            return attempt
        paid = money(Decimal(str(raw_amount)))
        if paid < attempt.amount:
            _mark_failed(attempt, f"Paid KES {paid} but KES {attempt.amount} was due", raw=data)
            return attempt
        code = extract_mpesa_code(data)
        if not code:
            logger.warning("PayHero SUCCESS for %s has no M-Pesa receipt code; receipt will say 'Not provided'",
                           attempt.external_reference)
        finalize_payment(attempt.pk, amount_charged=paid, currency="KES", transaction_code=code, raw=data)
        attempt.refresh_from_db()
    elif status in ("FAILED", "CANCELLED", "CANCELED", "REVERSED"):
        if attempt.status == PaymentAttempt.Status.PENDING:
            _mark_failed(attempt, f"M-Pesa status {status}", raw=data)
    return attempt


# --- PayPal ---------------------------------------------------------------------------

def start_paypal(invoice):
    """Create a PayPal order for the USD equivalent shown on the page. Returns the PayPal checkout URL."""
    if not paypal_configured():
        raise PaymentError("PayPal payments are not set up yet.")
    if not payable(invoice):
        raise PaymentError("This invoice is not open for payment.")
    quote = usd_quote(invoice)
    if not quote or quote["amount"] <= 0:
        raise PaymentError("PayPal is unavailable: the KES to USD rate is not set in Settings.")

    attempt = PaymentAttempt.objects.create(
        invoice=invoice,
        method=PaymentAttempt.Method.PAYPAL,
        currency="USD",
        amount=quote["amount"],
        kes_amount=invoice.balance_due,
    )
    biz = BusinessSettings.load()
    try:
        order = paypal.create_order(
            value=quote["amount"],
            currency="USD",
            custom_id=attempt.external_reference,
            reference_id=invoice.number or str(invoice.pk),
            description=f"Invoice {invoice.number}",
            brand_name=biz.business_name or "Invoice",
            return_url=settings.SITE_URL + reverse("paypal_return", args=[invoice.public_token]),
            cancel_url=settings.SITE_URL + reverse("paypal_cancel", args=[invoice.public_token]),
        )
    except paypal.PayPalError as exc:
        logger.error("PayPal order failed for %s: %s", attempt.external_reference, exc)
        _mark_failed(attempt, "Could not create PayPal order")
        raise PaymentError("PayPal checkout could not be started. Please try again.") from exc

    attempt.provider_reference = order["id"]
    attempt.raw_response = order
    attempt.save(update_fields=["provider_reference", "raw_response", "updated_at"])
    return paypal.approve_url(order)


def cancel_paypal(token, invoice):
    attempt = PaymentAttempt.objects.filter(
        invoice=invoice, method=PaymentAttempt.Method.PAYPAL, provider_reference=token,
        status=PaymentAttempt.Status.PENDING,
    ).first()
    if attempt:
        attempt.status = PaymentAttempt.Status.CANCELLED
        attempt.failure_reason = "Cancelled at PayPal"
        attempt.save(update_fields=["status", "failure_reason", "updated_at"])


def sync_paypal_order(order_id):
    """Fetch (and if approved, capture) a PayPal order and confirm it strictly. Used by return page and webhook."""
    attempt = (PaymentAttempt.objects.select_related("invoice")
               .filter(method=PaymentAttempt.Method.PAYPAL, provider_reference=order_id).first())
    if attempt is None:
        logger.warning("PayPal order %s does not match any attempt", order_id)
        return None
    if attempt.status == PaymentAttempt.Status.SUCCEEDED:
        return attempt
    try:
        order = paypal.get_order(order_id)
        if order.get("status") == "APPROVED":
            order = paypal.capture_order(order_id)
    except paypal.PayPalError as exc:
        logger.warning("PayPal sync failed for %s: %s", order_id, exc)
        return attempt
    if order.get("status") != "COMPLETED":
        return attempt

    unit = (order.get("purchase_units") or [{}])[0]
    if unit.get("custom_id") != attempt.external_reference:
        _mark_failed(attempt, "PayPal order reference does not match", raw=order)
        return attempt
    completed = [c for c in unit.get("payments", {}).get("captures", []) if c.get("status") == "COMPLETED"]
    if not completed:
        return attempt
    capture = completed[0]
    amount = capture["amount"]
    value = money(Decimal(amount["value"]))
    if amount.get("currency_code") != "USD" or value != attempt.amount:
        _mark_failed(attempt, f"Captured {value} {amount.get('currency_code')}, expected {attempt.amount} USD", raw=order)
        return attempt
    finalize_payment(attempt.pk, amount_charged=value, currency="USD",
                     transaction_code=capture["id"], raw=order)
    attempt.refresh_from_db()
    return attempt


def check_attempt(attempt):
    if attempt.method == PaymentAttempt.Method.MPESA:
        return check_mpesa(attempt)
    if attempt.method == PaymentAttempt.Method.PAYPAL and attempt.provider_reference:
        return sync_paypal_order(attempt.provider_reference) or attempt
    return attempt


# --- finalisation -------------------------------------------------------------------

def _review(attempt, reason, transaction_code, raw):
    attempt.status = PaymentAttempt.Status.FAILED
    attempt.transaction_code = transaction_code
    attempt.failure_reason = reason
    attempt.raw_response = raw
    attempt.save()
    logger.error("Payment %s needs review: %s", transaction_code, reason)
    return None


def finalize_payment(attempt_pk, *, amount_charged, currency, transaction_code, raw):
    """Record one verified payment as its own receipt, then re-derive the invoice status. Idempotent."""
    with transaction.atomic():
        attempt = PaymentAttempt.objects.select_for_update().get(pk=attempt_pk)
        invoice = Invoice.objects.select_for_update().get(pk=attempt.invoice_id)
        if attempt.status == PaymentAttempt.Status.SUCCEEDED:
            return None  # duplicate callback or webhook

        remaining = invoice.balance_due
        credit = attempt.kes_amount
        if invoice.status == Invoice.Status.DRAFT or remaining <= 0:
            return _review(attempt, "Verified payment arrived after the invoice was already paid. Review manually.",
                           transaction_code, raw)
        if credit <= 0 or credit > remaining + CREDIT_TOLERANCE:
            return _review(attempt, f"Verified payment KES {credit} is more than the KES {remaining} still due. "
                                    "Review manually.", transaction_code, raw)
        credit = min(credit, remaining)

        attempt.status = PaymentAttempt.Status.SUCCEEDED
        attempt.transaction_code = transaction_code
        attempt.failure_reason = ""
        attempt.raw_response = raw
        attempt.save()

        receipt = Receipt.objects.create(
            invoice=invoice,
            attempt=attempt,
            amount=amount_charged,
            currency=currency,
            amount_kes=credit,
            balance=max(remaining - credit, Decimal("0.00")),
            method=attempt.get_method_display(),
            transaction_code=transaction_code,
            paid_at=timezone.now(),
        )
        invoice.recompute_status()

    receipt_pk = receipt.pk
    transaction.on_commit(lambda: send_receipt_email(receipt_pk))
    return receipt


def send_receipt_email(receipt_pk):
    receipt = Receipt.objects.select_related("invoice__client").get(pk=receipt_pk)
    recipient = receipt.invoice.client.email
    if not recipient or receipt.email_sent_at:
        return
    biz = BusinessSettings.load()
    link = settings.SITE_URL + receipt.public_path
    body = (
        f"Hello {receipt.invoice.client.name},\n\n"
        f"Thank you. We received your payment for invoice {receipt.invoice.number}.\n"
        f"Receipt {receipt.number}: {receipt.currency} {receipt.amount:,.2f} "
        f"(KES {receipt.amount_kes:,.2f}) via {receipt.method}, reference {receipt.transaction_code}.\n"
        f"Balance still due: KES {receipt.balance:,.2f}.\n\n"
        f"Download your receipt: {link}\n\n{biz.business_name}"
    )
    msg = EmailMessage(
        subject=f"Receipt {receipt.number} from {biz.business_name}",
        body=body,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[recipient],
    )
    try:
        msg.attach(f"{receipt.number}.pdf", documents.receipt_pdf(receipt), "application/pdf")
    except Exception:  # PDF engine unavailable: still send the link
        logger.exception("Could not render receipt PDF for %s", receipt.number)
    try:
        msg.send()
    except Exception:
        logger.exception("Could not email receipt %s", receipt.number)
        return
    receipt.email_sent_at = timezone.now()
    receipt.save(update_fields=["email_sent_at"])
