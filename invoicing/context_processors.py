from .models import BusinessSettings


def business(request):
    """Expose the owner's branding to templates. Only used by owner-facing and public pages."""
    return {"biz": BusinessSettings.load()}
