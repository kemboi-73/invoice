"""Shared document context and PDF rendering for invoices and receipts (A4, print-ready)."""

import base64
import mimetypes
from pathlib import Path

from django.conf import settings
from django.template.loader import render_to_string

from .models import BusinessSettings

STATIC_CSS = Path(settings.BASE_DIR) / "static" / "css" / "document.css"


def _file_data_uri(field):
    """Embed an uploaded image as a data URI so WeasyPrint never needs file paths or network access."""
    if not field:
        return None
    try:
        with field.open("rb") as fh:
            data = fh.read()
    except OSError:
        return None
    mime = mimetypes.guess_type(field.name)[0] or "image/png"
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


def business_context():
    biz = BusinessSettings.load()
    return {
        "biz": biz,
        "logo_uri": _file_data_uri(biz.logo),
        "signature_uri": _file_data_uri(biz.signature),
    }


def invoice_context(invoice):
    ctx = business_context()
    ctx["invoice"] = invoice
    ctx["items"] = invoice.items.all()
    return ctx


def receipt_context(receipt):
    ctx = business_context()
    ctx["receipt"] = receipt
    ctx["invoice"] = receipt.invoice
    ctx["items"] = receipt.invoice.items.all()
    return ctx


def _doc_css():
    return STATIC_CSS.read_text(encoding="utf-8")


class PDFUnavailable(Exception):
    """WeasyPrint's native libraries (Pango/GTK) are not installed on this machine."""


def render_pdf(template_name, context):
    # Imported lazily so the rest of the app (and tests that do not render PDFs) load without GTK.
    try:
        from weasyprint import HTML
    except (OSError, ImportError) as exc:
        raise PDFUnavailable(
            "PDF generation needs WeasyPrint's Pango/GTK libraries, which are not installed on this computer. "
            "They are installed on the Ubuntu server."
        ) from exc

    ctx = dict(context)
    ctx["doc_css"] = _doc_css()
    html = render_to_string(template_name, ctx)
    return HTML(string=html).write_pdf()


def invoice_pdf(invoice):
    return render_pdf("invoicing/pdf/invoice.html", invoice_context(invoice))


def receipt_pdf(receipt):
    return render_pdf("invoicing/pdf/receipt.html", receipt_context(receipt))
