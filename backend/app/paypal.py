"""Minimal PayPal REST client, sandbox only.

Three PayPal APIs are used:
  * Orders v2 (Checkout): an institution pays a security-deposit shortfall.
  * Payouts: the bureau sends a settlement transfer for a released deposit.
  * Webhooks: PayPal tells Amanat that something changed (signature checked by PayPal itself).

The client only ever talks to the PayPal *sandbox*, so no real money can move. Credentials are
read from the environment (see `.env.example`), are sent only to PayPal, and never appear in
responses, logs or error messages.
"""

import json as jsonlib
import threading
import time
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException, status

from app import config

SANDBOX_BASE_URL = "https://api-m.sandbox.paypal.com"
_TIMEOUT = httpx.Timeout(20.0, connect=10.0)

# Tests replace this with an `httpx.MockTransport`; production leaves it as None.
_transport: httpx.BaseTransport | None = None

# One cached OAuth token per credential pair: (client_id, secret, token, monotonic expiry).
_token_lock = threading.Lock()
_token: tuple[str, str, str, float] | None = None


class PaypalError(HTTPException):
    """A failed PayPal call, reported to the browser as 502.

    `outcome_unknown` is the important part: True means PayPal may have acted on the request
    (timeout, 5xx), so the caller must not assume that no money moved.
    """

    def __init__(
        self, message: str, *, http_status: int | None = None, issue: str = "", outcome_unknown: bool = False,
        body: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(status_code=status.HTTP_502_BAD_GATEWAY, detail=message)
        self.http_status = http_status
        self.issue = issue
        self.outcome_unknown = outcome_unknown
        self.body = body or {}


def is_configured() -> bool:
    cfg = config.settings
    return bool(cfg.paypal_client_id and cfg.paypal_client_secret)


def require_configured() -> None:
    if not is_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="PayPal is not configured. Add PAYPAL_CLIENT_ID and PAYPAL_CLIENT_SECRET to backend/.env.",
        )


def inr_to_charge(amount_inr: Decimal | float) -> tuple[Decimal, Decimal]:
    """Convert rupees to the sandbox currency at the fixed demo rate. Returns (amount, rate)."""
    rate = Decimal(str(config.settings.paypal_inr_per_unit))
    if rate <= 0:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Invalid PayPal exchange rate")
    value = (Decimal(str(amount_inr)) / rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return max(value, Decimal("0.01")), rate


def _money(value: Decimal) -> str:
    return f"{value:.2f}"


def _upstream(message: str) -> PaypalError:
    return PaypalError(message)


def _json_body(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _error_text(response: httpx.Response) -> str:
    body = _json_body(response)
    parts = [str(body.get("message") or body.get("error_description") or body.get("name") or "")]
    for item in (body.get("details") or [])[:2]:
        issue = item.get("description") or item.get("issue")
        if issue:
            parts.append(str(issue))
    text = " - ".join(p for p in parts if p) or f"HTTP {response.status_code}"
    return text[:240]


def _access_token(client: httpx.Client, *, refresh: bool = False) -> str:
    global _token
    cfg = config.settings
    with _token_lock:
        if not refresh and _token and _token[:2] == (cfg.paypal_client_id, cfg.paypal_client_secret):
            if time.monotonic() < _token[3]:
                return _token[2]
        response = client.post(
            "/v1/oauth2/token",
            auth=(cfg.paypal_client_id, cfg.paypal_client_secret),
            data={"grant_type": "client_credentials"},
        )
        if response.status_code in (400, 401, 403):
            raise _upstream("PayPal rejected the sandbox credentials. Check PAYPAL_CLIENT_ID and PAYPAL_CLIENT_SECRET.")
        body = _json_body(response)
        token = body.get("access_token")
        if response.status_code >= 400 or not token:
            raise _upstream("PayPal did not return an access token")
        lifetime = max(0.0, float(body.get("expires_in") or 0) - 60)
        _token = (cfg.paypal_client_id, cfg.paypal_client_secret, str(token), time.monotonic() + lifetime)
        return str(token)


def _request(
    method: str,
    path: str,
    *,
    json: dict[str, Any] | None = None,
    raw_body: bytes | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    require_configured()
    headers = {"Content-Type": "application/json", "Prefer": "return=representation"}
    if request_id:
        headers["PayPal-Request-Id"] = request_id  # idempotency key
    content = raw_body if raw_body is not None else (jsonlib.dumps(json).encode() if json is not None else None)
    try:
        with httpx.Client(base_url=SANDBOX_BASE_URL, timeout=_TIMEOUT, transport=_transport) as client:
            headers["Authorization"] = f"Bearer {_access_token(client)}"
            response = client.request(method, path, content=content, headers=headers)
            if response.status_code == 401:  # token revoked before its expiry
                headers["Authorization"] = f"Bearer {_access_token(client, refresh=True)}"
                response = client.request(method, path, content=content, headers=headers)
    except httpx.HTTPError as exc:
        raise PaypalError(
            "Could not reach PayPal. Check the network connection and try again.", outcome_unknown=True
        ) from exc
    if response.status_code >= 400:
        body = _json_body(response)
        details = body.get("details") or [{}]
        raise PaypalError(
            f"PayPal rejected the request: {_error_text(response)}",
            http_status=response.status_code,
            issue=str(details[0].get("issue") or body.get("name") or ""),
            outcome_unknown=response.status_code >= 500 or response.status_code in (408, 409, 429),
            body=body,
        )
    try:
        return response.json()
    except ValueError as exc:
        raise PaypalError("PayPal returned an unreadable response", outcome_unknown=True) from exc


def create_order(
    *,
    amount: Decimal,
    currency: str,
    reference: str,
    description: str,
    return_url: str,
    cancel_url: str,
    request_id: str,
) -> tuple[str, str]:
    """Create a CAPTURE order. Returns (order_id, url the payer must open to approve it)."""
    data = _request(
        "POST",
        "/v2/checkout/orders",
        request_id=request_id,
        json={
            "intent": "CAPTURE",
            "purchase_units": [
                {
                    "reference_id": reference,
                    "custom_id": reference,
                    "description": description[:127],
                    "amount": {"currency_code": currency, "value": _money(amount)},
                }
            ],
            "payment_source": {
                "paypal": {
                    "experience_context": {
                        "brand_name": "Amanat",
                        "user_action": "PAY_NOW",
                        "shipping_preference": "NO_SHIPPING",
                        "return_url": return_url,
                        "cancel_url": cancel_url,
                    }
                }
            },
        },
    )
    order_id = data.get("id")
    approve = next(
        (link.get("href") for link in data.get("links", []) if link.get("rel") in ("payer-action", "approve")),
        None,
    )
    if not order_id or not approve:
        raise _upstream("PayPal did not return an approval link")
    return str(order_id), str(approve)


@dataclass(frozen=True)
class OrderState:
    """What PayPal says about an order. The only input Amanat accepts as proof of payment."""

    order_id: str
    status: str
    reference: str | None
    amount: Decimal | None
    currency: str | None
    capture_id: str | None = None
    capture_status: str | None = None
    capture_amount: Decimal | None = None
    capture_currency: str | None = None
    payer_email: str | None = None


def _decimal(value: Any) -> Decimal | None:
    try:
        return Decimal(str(value)) if value is not None else None
    except InvalidOperation:
        return None


def _order_state(data: dict[str, Any]) -> OrderState:
    unit = (data.get("purchase_units") or [{}])[0]
    amount = unit.get("amount") or {}
    capture = ((unit.get("payments") or {}).get("captures") or [{}])[0]
    captured = capture.get("amount") or {}
    return OrderState(
        order_id=str(data.get("id") or ""),
        status=str(data.get("status") or ""),
        reference=unit.get("custom_id") or capture.get("custom_id") or unit.get("reference_id"),
        amount=_decimal(amount.get("value")),
        currency=amount.get("currency_code"),
        capture_id=capture.get("id"),
        capture_status=capture.get("status"),
        capture_amount=_decimal(captured.get("value")),
        capture_currency=captured.get("currency_code"),
        payer_email=(data.get("payer") or {}).get("email_address"),
    )


def get_order(order_id: str) -> OrderState:
    return _order_state(_request("GET", f"/v2/checkout/orders/{order_id}"))


def capture_order(order_id: str, *, request_id: str) -> None:
    """Ask PayPal to capture an approved order. Callers read the result back with `get_order`."""
    _request("POST", f"/v2/checkout/orders/{order_id}/capture", request_id=request_id, json={})


def create_payout(
    *,
    batch_id: str,
    item_id: str,
    receiver_email: str,
    amount: Decimal,
    currency: str,
    note: str,
) -> dict[str, Any]:
    """Send one payout. `batch_id` doubles as the idempotency key. Returns payout_batch_id and status."""
    try:
        data = _request(
            "POST",
            "/v1/payments/payouts",
            request_id=batch_id,
            json={
                "sender_batch_header": {
                    "sender_batch_id": batch_id,
                    "email_subject": "Security deposit refund from Amanat",
                    "email_message": note[:200],
                },
                "items": [
                    {
                        "recipient_type": "EMAIL",
                        "receiver": receiver_email,
                        "sender_item_id": item_id,
                        "note": note[:200],
                        "amount": {"value": _money(amount), "currency": currency},
                    }
                ],
            },
        )
    except PaypalError as exc:
        # An earlier attempt with this batch id did reach PayPal: adopt it instead of failing.
        original = _original_payout_id(exc.body)
        if original is None:
            raise
        return {"payout_batch_id": original, "batch_status": "PENDING"}
    header = data.get("batch_header") or {}
    batch = header.get("payout_batch_id")
    if not batch:
        raise PaypalError("PayPal did not return a payout batch id", outcome_unknown=True)
    return {"payout_batch_id": str(batch), "batch_status": str(header.get("batch_status", "PENDING"))}


def _original_payout_id(body: dict[str, Any]) -> str | None:
    """PayPal rejects a reused sender_batch_id with a link to the payout that already used it."""
    links = list(body.get("links") or [])
    for detail in body.get("details") or []:
        links.extend(detail.get("link") or detail.get("links") or [])
    for link in links:
        _, found, tail = str(link.get("href") or "").partition("/v1/payments/payouts/")
        if found and tail:
            return tail.split("?")[0].strip("/") or None
    return None


@dataclass(frozen=True)
class PayoutState:
    batch_status: str
    item_status: str | None
    error: str | None


def get_payout(payout_batch_id: str) -> PayoutState:
    data = _request("GET", f"/v1/payments/payouts/{payout_batch_id}")
    item = (data.get("items") or [{}])[0]
    error = item.get("errors") or {}
    return PayoutState(
        batch_status=str((data.get("batch_header") or {}).get("batch_status") or "PENDING"),
        item_status=item.get("transaction_status"),
        error=error.get("message") or error.get("name"),
    )


SIGNATURE_HEADERS = {
    "auth_algo": "paypal-auth-algo",
    "cert_url": "paypal-cert-url",
    "transmission_id": "paypal-transmission-id",
    "transmission_sig": "paypal-transmission-sig",
    "transmission_time": "paypal-transmission-time",
}


def verify_webhook(headers: Any, raw_event: bytes) -> bool:
    """Ask PayPal whether it really sent this event to *our* webhook.

    `raw_event` must already be known to be one valid JSON object. It is embedded byte for byte:
    parsing and re-serialising it would change the bytes PayPal signed.
    """
    fields = {name: headers.get(header) for name, header in SIGNATURE_HEADERS.items()}
    if not all(fields.values()):
        return False
    cert = urlsplit(fields["cert_url"])
    if cert.scheme != "https" or not (cert.hostname or "").endswith(".paypal.com"):
        return False
    envelope = jsonlib.dumps({**fields, "webhook_id": config.settings.paypal_webhook_id})
    body = envelope[:-1].encode() + b', "webhook_event": ' + raw_event + b"}"
    try:
        result = _request("POST", "/v1/notifications/verify-webhook-signature", raw_body=body)
    except PaypalError as exc:
        if exc.http_status in (400, 422):  # malformed signature fields
            return False
        raise
    return result.get("verification_status") == "SUCCESS"
