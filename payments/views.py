import hmac
import json
import logging
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.http import Http404, HttpResponse, HttpResponseBadRequest, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from invoicing.models import Invoice

from . import paypal, services
from .models import PaymentAttempt
from .services import PaymentError

logger = logging.getLogger("payments")


def _open_invoice(token):
    invoice = get_object_or_404(Invoice, public_token=token)
    if invoice.status == Invoice.Status.DRAFT:
        raise Http404()
    return invoice


def _back_to_invoice(token, **params):
    url = reverse("public_invoice", args=[token])
    return redirect(f"{url}?{urlencode(params)}" if params else url)


@require_POST
def mpesa_start(request, token):
    invoice = _open_invoice(token)
    phone = request.POST.get("phone", "")[:20]
    amount = request.POST.get("amount", "")[:20]
    try:
        services.start_mpesa(invoice, phone, amount)
    except PaymentError as exc:
        messages.error(request, str(exc))
        return _back_to_invoice(token, phone=phone)
    messages.info(request, "Check your phone and enter your M-Pesa PIN. We will confirm the payment automatically.")
    return _back_to_invoice(token)


@require_POST
def paypal_start(request, token):
    invoice = _open_invoice(token)
    try:
        approve = services.start_paypal(invoice)
    except PaymentError as exc:
        messages.error(request, str(exc))
        return _back_to_invoice(token)
    return redirect(approve)


@require_GET
def paypal_return(request, token):
    invoice = _open_invoice(token)
    order_id = request.GET.get("token", "")
    attempt = services.sync_paypal_order(order_id) if order_id else None
    if attempt is None or attempt.invoice_id != invoice.pk:
        messages.error(request, "We could not find that PayPal payment. If you were charged, contact us.")
    elif attempt.status == PaymentAttempt.Status.SUCCEEDED:
        messages.success(request, "Payment received. Thank you.")
    else:
        messages.info(request, "PayPal is still confirming your payment. This page will update automatically.")
    return _back_to_invoice(token)


@require_GET
def paypal_cancel(request, token):
    invoice = _open_invoice(token)
    services.cancel_paypal(request.GET.get("token", ""), invoice)
    messages.info(request, "PayPal checkout was cancelled. You can try again.")
    return _back_to_invoice(token)


@require_GET
def attempt_status(request, token, attempt_id):
    """Polled by the public page while a payment is pending. Confirms via provider APIs, never trusts the page."""
    attempt = get_object_or_404(PaymentAttempt.objects.select_related("invoice"),
                                pk=attempt_id, invoice__public_token=token)
    if attempt.status == PaymentAttempt.Status.PENDING:
        attempt = services.check_attempt(attempt)
    invoice = Invoice.objects.get(pk=attempt.invoice_id)
    return JsonResponse({
        "status": attempt.status,
        "invoice_paid": invoice.status == Invoice.Status.PAID,
        "failure_reason": attempt.failure_reason if attempt.status == PaymentAttempt.Status.FAILED else "",
    })


@csrf_exempt
@require_POST
def payhero_callback(request):
    """PayHero's callback. CSRF-exempt because PayHero cannot send a token, so a shared secret in the URL guards it.

    The body is treated as a hint only. The payment is confirmed through transaction-status.
    """
    expected = settings.PAYHERO.get("CALLBACK_SECRET", "")
    supplied = request.GET.get("secret", "")
    if not expected or not hmac.compare_digest(supplied, expected):
        return HttpResponseForbidden()
    try:
        body = json.loads(request.body or b"{}")
    except ValueError:
        return HttpResponseBadRequest()
    if not isinstance(body, dict):
        return HttpResponseBadRequest()

    ext = str(body.get("external_reference") or "")[:64]
    ref = str(body.get("reference") or "")[:128]
    attempt = None
    if ext:
        attempt = PaymentAttempt.objects.filter(method=PaymentAttempt.Method.MPESA, external_reference=ext).first()
    if attempt is None and ref:
        attempt = PaymentAttempt.objects.filter(method=PaymentAttempt.Method.MPESA, provider_reference=ref).first()
    if attempt is None:
        logger.warning("PayHero callback for unknown reference %r / %r", ext, ref)
    else:
        services.check_mpesa(attempt)
    # Always 200 once authenticated, so the provider does not keep retrying.
    return JsonResponse({"ok": True})


@csrf_exempt
@require_POST
def paypal_webhook(request):
    try:
        event = json.loads(request.body or b"{}")
    except ValueError:
        return HttpResponseBadRequest()
    if not isinstance(event, dict):
        return HttpResponseBadRequest()
    try:
        verified = paypal.verify_webhook_signature(request.headers, event)
    except paypal.PayPalError:
        logger.exception("PayPal webhook verification could not run")
        return HttpResponse(status=500)  # PayPal retries on 5xx
    if not verified:
        logger.warning("PayPal webhook signature rejected")
        return HttpResponseForbidden()

    resource = event.get("resource") or {}
    event_type = str(event.get("event_type", ""))
    if event_type.startswith("PAYMENT.CAPTURE"):
        order_id = ((resource.get("supplementary_data") or {}).get("related_ids") or {}).get("order_id", "")
    elif event_type.startswith("CHECKOUT.ORDER"):
        order_id = resource.get("id", "")
    else:
        order_id = ""
    if order_id:
        services.sync_paypal_order(str(order_id)[:128])
    return JsonResponse({"ok": True})
