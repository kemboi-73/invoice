"""PayPal Orders API v2 client. Sandbox and live hosts are chosen by PAYPAL_MODE."""

import time
import uuid

import requests
from django.conf import settings


class PayPalError(Exception):
    pass


_token_cache = {"token": None, "expires": 0.0}


def _cfg():
    cfg = settings.PAYPAL
    if not cfg.get("CLIENT_ID") or not cfg.get("CLIENT_SECRET"):
        raise PayPalError("PayPal is not configured (PAYPAL_CLIENT_ID / PAYPAL_CLIENT_SECRET).")
    host = "https://api-m.sandbox.paypal.com" if cfg.get("MODE") != "live" else "https://api-m.paypal.com"
    return cfg, host


def _check(resp):
    try:
        data = resp.json() if resp.content else {}
    except ValueError:
        data = {}
    if resp.status_code >= 400:
        raise PayPalError(f"PayPal HTTP {resp.status_code}: {str(data)[:300]}")
    return data


def _access_token(cfg, host):
    now = time.monotonic()
    if _token_cache["token"] and now < _token_cache["expires"]:
        return _token_cache["token"]
    try:
        resp = requests.post(
            f"{host}/v1/oauth2/token",
            data={"grant_type": "client_credentials"},
            auth=(cfg["CLIENT_ID"], cfg["CLIENT_SECRET"]),
            timeout=cfg["TIMEOUT"],
        )
    except requests.RequestException as exc:
        raise PayPalError(f"Could not reach PayPal: {exc}") from exc
    data = _check(resp)
    _token_cache["token"] = data["access_token"]
    _token_cache["expires"] = now + int(data.get("expires_in", 300)) - 60
    return _token_cache["token"]


def _request(method, path, *, json_body=None, idempotent=False):
    cfg, host = _cfg()
    headers = {"Authorization": f"Bearer {_access_token(cfg, host)}", "Content-Type": "application/json"}
    if idempotent:
        headers["PayPal-Request-Id"] = uuid.uuid4().hex
    try:
        resp = requests.request(method, f"{host}{path}", json=json_body, headers=headers, timeout=cfg["TIMEOUT"])
    except requests.RequestException as exc:
        raise PayPalError(f"Could not reach PayPal: {exc}") from exc
    return _check(resp)


def create_order(*, value, currency, custom_id, reference_id, description, brand_name, return_url, cancel_url):
    body = {
        "intent": "CAPTURE",
        "purchase_units": [{
            "reference_id": reference_id,
            "custom_id": custom_id,
            "description": description[:127],
            "amount": {"currency_code": currency, "value": str(value)},
        }],
        "payment_source": {
            "paypal": {
                "experience_context": {
                    "brand_name": brand_name[:127],
                    "landing_page": "LOGIN",
                    "user_action": "PAY_NOW",
                    "shipping_preference": "NO_SHIPPING",
                    "return_url": return_url,
                    "cancel_url": cancel_url,
                },
            },
        },
    }
    return _request("POST", "/v2/checkout/orders", json_body=body, idempotent=True)


def approve_url(order):
    for link in order.get("links", []):
        if link.get("rel") in ("payer-action", "approve"):
            return link["href"]
    raise PayPalError("PayPal did not return a checkout link.")


def get_order(order_id):
    return _request("GET", f"/v2/checkout/orders/{order_id}")


def capture_order(order_id):
    return _request("POST", f"/v2/checkout/orders/{order_id}/capture", json_body={}, idempotent=True)


def verify_webhook_signature(headers, event):
    """Ask PayPal whether the webhook really came from PayPal. Returns True only on SUCCESS."""
    cfg, _ = _cfg()
    if not cfg.get("WEBHOOK_ID"):
        raise PayPalError("PAYPAL_WEBHOOK_ID is not set.")
    body = {
        "auth_algo": headers.get("PAYPAL-AUTH-ALGO", ""),
        "cert_url": headers.get("PAYPAL-CERT-URL", ""),
        "transmission_id": headers.get("PAYPAL-TRANSMISSION-ID", ""),
        "transmission_sig": headers.get("PAYPAL-TRANSMISSION-SIG", ""),
        "transmission_time": headers.get("PAYPAL-TRANSMISSION-TIME", ""),
        "webhook_id": cfg["WEBHOOK_ID"],
        "webhook_event": event,
    }
    data = _request("POST", "/v1/notifications/verify-webhook-signature", json_body=body)
    return data.get("verification_status") == "SUCCESS"
