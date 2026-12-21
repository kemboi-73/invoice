import re
from urllib.parse import quote


def normalise_ke_phone(raw):
    """Return digits in international form for Kenyan numbers: 0712... -> 254712..., +254... -> 254...

    Returns "" if the input is empty or does not look like a phone number.
    """
    digits = re.sub(r"\D", "", raw or "")
    if digits.startswith("0") and len(digits) == 10:
        digits = "254" + digits[1:]
    elif digits.startswith(("7", "1")) and len(digits) == 9:
        digits = "254" + digits
    if re.fullmatch(r"254[17]\d{8}", digits):
        return digits
    return ""


def whatsapp_url(phone, text):
    number = normalise_ke_phone(phone)
    base = f"https://wa.me/{number}" if number else "https://wa.me/"
    return f"{base}?text={quote(text)}"


def mailto_url(email, subject, body):
    return f"mailto:{quote(email or '')}?subject={quote(subject)}&body={quote(body)}"
