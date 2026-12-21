"""PayHero client (M-Pesa STK Push). Docs: https://docs.payhero.co.ke

The STK callback is a signal only. Callers must confirm with transaction_status() and require SUCCESS.
"""

import logging

import requests
from django.conf import settings

logger = logging.getLogger("payments")


class PayHeroError(Exception):
    pass


def _config():
    cfg = settings.PAYHERO
    token = (cfg.get("BASIC_AUTH") or "").strip()
    if token.lower().startswith("basic "):
        token = token[6:].strip()
    if not token or not cfg.get("CHANNEL_ID"):
        raise PayHeroError("PayHero is not configured (PAYHERO_BASIC_AUTH / PAYHERO_CHANNEL_ID).")
    return cfg, token


def _headers(token):
    return {"Authorization": f"Basic {token}", "Content-Type": "application/json", "Accept": "application/json"}


def _json_or_error(resp):
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if resp.status_code >= 400:
        raise PayHeroError(f"PayHero HTTP {resp.status_code}: {str(data)[:300]}")
    return data


def initiate_stk_push(*, amount, phone_number, external_reference, callback_url, customer_name=""):
    """POST /api/v2/payments. Returns the response dict; status is initially QUEUED."""
    cfg, token = _config()
    payload = {
        "amount": int(amount),
        "phone_number": phone_number,
        "channel_id": int(cfg["CHANNEL_ID"]),
        "provider": "m-pesa",
        "external_reference": external_reference,
        "callback_url": callback_url,
    }
    if customer_name:
        payload["customer_name"] = customer_name[:60]
    try:
        resp = requests.post(
            f"{cfg['BASE_URL']}/api/v2/payments",
            json=payload,
            headers=_headers(token),
            timeout=cfg["TIMEOUT"],
        )
    except requests.RequestException as exc:
        raise PayHeroError(f"Could not reach PayHero: {exc}") from exc
    data = _json_or_error(resp)
    if not data.get("success") or not data.get("reference"):
        raise PayHeroError(f"PayHero rejected the request: {str(data)[:300]}")
    return data


def transaction_status(reference):
    """GET /api/v2/transaction-status?reference=... The authoritative check for payment success."""
    cfg, token = _config()
    try:
        resp = requests.get(
            f"{cfg['BASE_URL']}/api/v2/transaction-status",
            params={"reference": reference},
            headers=_headers(token),
            timeout=cfg["TIMEOUT"],
        )
    except requests.RequestException as exc:
        raise PayHeroError(f"Could not reach PayHero: {exc}") from exc
    return _json_or_error(resp)
