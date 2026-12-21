from django.contrib.staticfiles import finders
from django.templatetags.static import static

from .models import BusinessSettings

# Official brand logos. Drop the approved files into static/img/ under these names to replace the placeholders.
# The first file found for each brand is used. mpesa-trimmed.png is the M-PESA file with its white margin cropped off.
BRAND_LOGO_FILES = {
    "mpesa": ["img/mpesa-trimmed.png", "img/mpesa.png", "img/mpesa.svg"],
    "paypal": ["img/paypal.png", "img/paypal.svg"],
}


def business(request):
    """Expose the owner's branding to templates. Only used by owner-facing and public pages."""
    return {"biz": BusinessSettings.load()}


def brand_logos(request):
    """URL of each official logo if its file is present, else None (the template shows a labelled placeholder)."""
    urls = {}
    for key, candidates in BRAND_LOGO_FILES.items():
        found = next((p for p in candidates if finders.find(p)), None)
        urls[f"{key}_logo_url"] = static(found) if found else None
    return urls
