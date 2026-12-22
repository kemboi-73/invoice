from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Q, Sum
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from payments import services as pay
from payments.models import PaymentAttempt

from . import documents
from .forms import BusinessSettingsForm, ClientForm, InvoiceForm, LineItemFormSet
from .models import BusinessSettings, Client, Invoice, Receipt, money
from .utils import mailto_url, normalise_ke_phone, whatsapp_url


def _error_page(title, message, status):
    """Friendly error page. Renders without the request context, so it works even if the database is down."""
    html = render_to_string("errors/message.html", {"title": title, "message": message})
    return HttpResponse(html, status=status)


def csrf_failure(request, reason=""):
    return _error_page(
        "This form has expired",
        "Your session or the payment form timed out. Go back, reload the page and try again.",
        403,
    )


def permission_denied(request, exception=None):
    return _error_page("Not allowed", "You do not have permission to do that.", 403)


def page_not_found(request, exception=None):
    return _error_page("Page not found", "The page you are looking for does not exist or has moved.", 404)


def server_error(request):
    return _error_page(
        "Something went wrong",
        "We hit a problem on our side. Please try again in a minute. If it keeps happening, contact the sender.",
        500,
    )


def _pdf_response(pdf_bytes, filename):
    resp = HttpResponse(pdf_bytes, content_type="application/pdf")
    resp["Content-Disposition"] = f'inline; filename="{filename}"'
    return resp


def _pdf_or_message(request, render, redirect_to):
    """Owner-side PDF: show a friendly message instead of a 500 when the PDF engine is missing."""
    try:
        return render()
    except documents.PDFUnavailable as exc:
        messages.error(request, str(exc))
        return redirect(redirect_to)


# --- Owner pages ----------------------------------------------------------------

@login_required
def dashboard(request):
    Invoice.objects.sync_overdue()
    qs = Invoice.objects.all()
    # "paid" is money actually received; "unpaid" and "overdue" are what is still owed on open invoices.
    open_invoices = [inv for inv in qs.filter(status__in=Invoice.OPEN_STATUSES) if inv.balance_due > 0]
    totals = {
        "paid": Receipt.objects.aggregate(s=Sum("amount_kes"))["s"] or Decimal("0.00"),
        "unpaid": sum((inv.balance_due for inv in open_invoices if inv.status != Invoice.Status.OVERDUE), Decimal("0.00")),
        "overdue": sum((inv.balance_due for inv in open_invoices if inv.status == Invoice.Status.OVERDUE), Decimal("0.00")),
    }
    counts = {
        "paid": qs.filter(status=Invoice.Status.PAID).count(),
        "unpaid": sum(1 for inv in open_invoices if inv.status != Invoice.Status.OVERDUE),
        "overdue": sum(1 for inv in open_invoices if inv.status == Invoice.Status.OVERDUE),
    }
    recent = qs.select_related("client")[:8]
    return render(request, "invoicing/dashboard.html", {
        "totals": totals, "counts": counts, "recent": recent,
    })


@login_required
def invoice_list(request):
    Invoice.objects.sync_overdue()
    q = request.GET.get("q", "").strip()
    status = request.GET.get("status", "")
    invoices = Invoice.objects.select_related("client")
    if q:
        invoices = invoices.filter(Q(number__icontains=q) | Q(client__name__icontains=q))
    if status in Invoice.Status.values:
        invoices = invoices.filter(status=status)
    return render(request, "invoicing/invoice_list.html", {
        "invoices": invoices[:200], "q": q, "status": status, "statuses": Invoice.Status.choices,
    })


def _save_invoice(form, formset, invoice):
    with transaction.atomic():
        invoice = form.save(commit=False)
        if form.cleaned_data.get("save_as_draft"):
            invoice.status = Invoice.Status.DRAFT
        elif invoice.status == Invoice.Status.DRAFT or not invoice.pk:
            invoice.status = Invoice.Status.UNPAID
        invoice.save()
        formset.instance = invoice
        formset.save()
        invoice.recalculate_totals()
        Invoice.objects.sync_overdue()
    return invoice


@login_required
def invoice_create(request):
    invoice = Invoice()
    if request.method == "POST":
        form = InvoiceForm(request.POST, instance=invoice)
        formset = LineItemFormSet(request.POST, instance=invoice)
        if form.is_valid() and formset.is_valid():
            invoice = _save_invoice(form, formset, invoice)
            messages.success(request, f"Invoice {invoice.number} saved.")
            return redirect("invoice_detail", pk=invoice.pk)
    else:
        form = InvoiceForm(instance=invoice)
        formset = LineItemFormSet(instance=invoice)
    return render(request, "invoicing/invoice_form.html", {"form": form, "formset": formset, "invoice": None})


@login_required
def invoice_edit(request, pk):
    invoice = get_object_or_404(Invoice, pk=pk)
    if invoice.is_locked():
        messages.error(request, "Paid invoices cannot be edited.")
        return redirect("invoice_detail", pk=pk)
    if pay.active_attempt(invoice):
        messages.error(request, "A payment is in progress for this invoice. Edit it once that finishes.")
        return redirect("invoice_detail", pk=pk)
    if request.method == "POST":
        form = InvoiceForm(request.POST, instance=invoice)
        formset = LineItemFormSet(request.POST, instance=invoice)
        if form.is_valid() and formset.is_valid():
            invoice = _save_invoice(form, formset, invoice)
            messages.success(request, f"Invoice {invoice.number} updated.")
            return redirect("invoice_detail", pk=invoice.pk)
    else:
        form = InvoiceForm(instance=invoice)
        formset = LineItemFormSet(instance=invoice)
    return render(request, "invoicing/invoice_form.html", {"form": form, "formset": formset, "invoice": invoice})


def _share_context(invoice):
    biz = BusinessSettings.load()
    name = biz.business_name
    amount = f"KES {invoice.total:,.2f}"
    text = (
        f"Hello {invoice.client.name}, here is invoice {invoice.number} from {name} "
        f"for {amount}, due {invoice.due_date:%d %b %Y}. Pay securely here: {invoice.public_url}"
    )
    subject = f"Invoice {invoice.number} from {name}"
    return {
        "whatsapp_url": whatsapp_url(invoice.client.phone, text),
        "email_url": mailto_url(invoice.client.email, subject, text),
        "share_text": text,
    }


@login_required
def invoice_detail(request, pk):
    Invoice.objects.sync_overdue()
    invoice = get_object_or_404(Invoice.objects.select_related("client"), pk=pk)
    ctx = {"invoice": invoice, "items": invoice.items.all(), "attempts": invoice.attempts.all()[:5]}
    ctx.update(documents.business_context())
    ctx.update(_share_context(invoice))
    ctx["receipts"] = invoice.receipts.all()
    # Fully paid invoices show their receipt, so the preview reads as the receipt.
    ctx["receipt"] = ctx["receipts"].first() if invoice.status == Invoice.Status.PAID else None
    return render(request, "invoicing/invoice_detail.html", ctx)


@login_required
def invoice_pdf(request, pk):
    invoice = get_object_or_404(Invoice, pk=pk)
    if invoice.status == Invoice.Status.DRAFT:
        messages.info(request, "Draft invoices can be previewed, but are not yet shared.")
    return _pdf_or_message(
        request,
        lambda: _pdf_response(documents.invoice_pdf(invoice), f"{invoice.number or 'draft'}.pdf"),
        reverse("invoice_detail", args=[invoice.pk]),
    )


@login_required
@require_POST
def invoice_issue(request, pk):
    """Turn a draft into an unpaid invoice so it can be shared."""
    invoice = get_object_or_404(Invoice, pk=pk)
    if invoice.status == Invoice.Status.DRAFT:
        invoice.status = Invoice.Status.UNPAID
        invoice.save()
        Invoice.objects.sync_overdue()
        messages.success(request, f"{invoice.number} is issued. Copy the payment link or send it to your client.")
    return redirect("invoice_detail", pk=pk)


@login_required
@require_POST
def invoice_record_paypal(request, pk):
    """Record a PayPal payment the client sent to the owner's email. PayPal sends no webhook for these."""
    invoice = get_object_or_404(Invoice, pk=pk)
    detail = redirect("invoice_detail", pk=pk)
    if not pay.payable(invoice):
        messages.error(request, "This invoice is not open for payment.")
        return detail

    txn = request.POST.get("transaction_id", "").strip()[:100]
    try:
        amount = Decimal(request.POST.get("amount", "").strip()).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        amount = None
    if not txn or amount is None or not amount.is_finite() or amount <= 0:
        messages.error(request, "Enter the PayPal transaction ID and the USD amount received.")
        return detail
    if PaymentAttempt.objects.filter(
        method=PaymentAttempt.Method.PAYPAL, transaction_code=txn, status=PaymentAttempt.Status.SUCCEEDED
    ).exists():
        messages.error(request, f"PayPal transaction {txn} is already recorded.")
        return detail

    rate = BusinessSettings.load().kes_per_usd
    if not rate or rate <= 0:
        messages.error(request, "Set the KES per USD rate in Settings before recording PayPal payments.")
        return detail
    balance = invoice.balance_due
    kes = money(amount * rate)
    if kes > balance + pay.CREDIT_TOLERANCE:
        messages.error(request, f"That is more than the balance due (KES {balance:,.2f}). Check the USD amount.")
        return detail

    attempt = PaymentAttempt.objects.create(
        invoice=invoice,
        method=PaymentAttempt.Method.PAYPAL,
        currency="USD",
        amount=amount,
        kes_amount=min(kes, balance),
    )
    receipt = pay.finalize_payment(
        attempt.pk,
        amount_charged=amount,
        currency="USD",
        transaction_code=txn,
        raw={"recorded_by": "owner"},
    )
    if receipt is None:
        messages.error(request, "Payment could not be recorded. Check the invoice and try again.")
    else:
        invoice.refresh_from_db()
        state = "is paid" if invoice.status == Invoice.Status.PAID else f"is part paid, KES {invoice.balance_due:,.2f} still due"
        messages.success(request, f"Payment recorded. Receipt {receipt.number} created and {invoice.number} {state}.")
    return detail


@login_required
def client_list(request):
    q = request.GET.get("q", "").strip()
    clients = Client.objects.all()
    if q:
        clients = clients.filter(Q(name__icontains=q) | Q(email__icontains=q) | Q(phone__icontains=q))
    return render(request, "invoicing/client_list.html", {"clients": clients, "q": q})


@login_required
def client_form(request, pk=None):
    client = get_object_or_404(Client, pk=pk) if pk else Client()
    if request.method == "POST":
        form = ClientForm(request.POST, instance=client)
        if form.is_valid():
            form.save()
            messages.success(request, "Client saved.")
            return redirect("client_list")
    else:
        form = ClientForm(instance=client)
    return render(request, "invoicing/client_form.html", {"form": form, "client": client if pk else None})


@login_required
def receipt_list(request):
    q = request.GET.get("q", "").strip()
    receipts = Receipt.objects.select_related("invoice__client")
    if q:
        receipts = receipts.filter(Q(number__icontains=q) | Q(invoice__number__icontains=q)
                                   | Q(invoice__client__name__icontains=q))
    return render(request, "invoicing/receipt_list.html", {"receipts": receipts[:200], "q": q})


@login_required
def receipt_pdf(request, pk):
    receipt = get_object_or_404(Receipt.objects.select_related("invoice__client"), pk=pk)
    return _pdf_or_message(
        request,
        lambda: _pdf_response(documents.receipt_pdf(receipt), f"{receipt.number}.pdf"),
        reverse("receipt_list"),
    )


@login_required
def business_settings(request):
    biz = BusinessSettings.load()
    if request.method == "POST":
        form = BusinessSettingsForm(request.POST, request.FILES, instance=biz)
        if form.is_valid():
            form.save()
            messages.success(request, "Settings saved.")
            return redirect("business_settings")
    else:
        form = BusinessSettingsForm(instance=biz)
    return render(request, "invoicing/settings.html", {"form": form})


# --- Public (no login; the unguessable token is the only access control) --------

def _public_invoice_or_404(token):
    invoice = get_object_or_404(Invoice.objects.select_related("client"), public_token=token)
    if invoice.status == Invoice.Status.DRAFT:
        from django.http import Http404
        raise Http404()
    Invoice.objects.sync_overdue()
    invoice.refresh_from_db(fields=["status"])
    return invoice


def public_invoice(request, token):
    invoice = _public_invoice_or_404(token)
    biz = BusinessSettings.load()
    # Client's saved phone, so M-Pesa can start with one tap. The ?phone= override is for retries after an error.
    client_phone = normalise_ke_phone(invoice.client.phone) or invoice.client.phone
    ctx = {
        "invoice": invoice,
        "items": invoice.items.all(),
        "receipts": invoice.receipts.all(),
        "receipt": invoice.receipts.first() if invoice.status == Invoice.Status.PAID else None,
        "paid_to_date": invoice.amount_received(),
        "balance_due": invoice.balance_due,
        "attempt": pay.latest_pending_attempt(invoice),
        "last_failed": pay.last_failed_attempt(invoice),
        "mpesa_enabled": biz.show_mpesa and pay.payhero_configured(),
        "paypal_enabled": biz.show_paypal and bool(biz.paypal_email),
        "paypal_email": biz.paypal_email,
        "usd": pay.usd_quote(invoice),
        "mpesa_amount": pay.mpesa_amount(invoice),
        "mpesa_phone": request.GET.get("phone", "")[:20] or client_phone[:20],
        "mpesa_needs_phone": not (request.GET.get("phone") or client_phone),
    }
    ctx.update(documents.business_context())
    ctx["show_payment"] = invoice.status != Invoice.Status.PAID
    return render(request, "invoicing/public_invoice.html", ctx)


def _pdf_unavailable_response():
    return HttpResponse("PDF is temporarily unavailable. Please try again later.", status=503, content_type="text/plain")


def public_invoice_pdf(request, token):
    invoice = _public_invoice_or_404(token)
    try:
        return _pdf_response(documents.invoice_pdf(invoice), f"{invoice.number}.pdf")
    except documents.PDFUnavailable:
        return _pdf_unavailable_response()


def public_receipt_pdf(request, token, pk=None):
    invoice = _public_invoice_or_404(token)
    receipts = invoice.receipts.all()
    # With no pk (older email links), serve the most recent receipt.
    receipt = receipts.filter(pk=pk).first() if pk else receipts.first()
    if receipt is None:
        from django.http import Http404
        raise Http404()
    try:
        return _pdf_response(documents.receipt_pdf(receipt), f"{receipt.number}.pdf")
    except documents.PDFUnavailable:
        return _pdf_unavailable_response()
