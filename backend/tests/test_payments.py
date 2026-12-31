"""PayPal sandbox payments: top-up, refund, webhooks, scoping, failures, races and audit.

PayPal itself is replaced by an `httpx.MockTransport`, so these tests never touch the network and
need no credentials. They check what Amanat sends to PayPal and what it records afterwards.
"""

import json
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app import config, payments, paypal
from app.audit import verify_chain
from app.db import SessionLocal
from app.models import (
    AuditLog,
    Fdr,
    FdrStatus,
    Institution,
    PaymentKind,
    PaymentStatus,
    PaypalTransaction,
    PaypalWebhookEvent,
    Purpose,
    User,
)
from app.rules import RuleContext

SECRET = "test-secret-value"
CLIENT_ID = "test-client-id"


class FakePayPal:
    """A small stateful PayPal: orders are created, approved and captured; payouts settle later."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict]] = []
        self.orders: dict[str, dict] = {}
        self.payouts: dict[str, dict] = {}  # by sender_batch_id
        self.fail_payout = False
        self.lose_payout_reply = False
        self.lose_capture_reply = False
        self.duplicate_batch_error = False
        self.decline = False
        self.capture_status = "COMPLETED"
        self.capture_value: str | None = None
        self.genuine_signature = "genuine"

    def calls(self, method: str, suffix: str) -> int:
        return sum(1 for m, path, _b in self.requests if m == method and path.endswith(suffix))

    def approve(self, order_id: str) -> None:
        self.orders[order_id]["status"] = "APPROVED"

    def settle_payout(self, batch_id: str, item_status: str) -> None:
        for payout in self.payouts.values():
            if payout["id"] == batch_id:
                payout["item"] = item_status

    def _capture(self, order: dict) -> None:
        unit = order["purchase_units"][0]
        amount = dict(unit["amount"])
        if self.capture_value:
            amount["value"] = self.capture_value
        order["status"] = "COMPLETED"
        order["payer"] = {"email_address": "buyer@example.com"}
        unit["payments"] = {
            "captures": [{"id": f"CAPTURE-{order['id']}", "status": self.capture_status, "amount": amount}]
        }

    def __call__(self, request: httpx.Request) -> httpx.Response:
        is_json = request.headers.get("content-type", "").startswith("application/json")
        body = json.loads(request.content) if request.content and is_json else {}
        method, path = request.method, request.url.path
        self.requests.append((method, path, body))
        if path == "/v1/oauth2/token":
            return httpx.Response(200, json={"access_token": "sandbox-token", "expires_in": 32000})
        if path == "/v1/notifications/verify-webhook-signature":
            # The event must arrive byte for byte, not re-serialised.
            genuine = body["transmission_sig"] == self.genuine_signature and b'"spaced"  :  1' in request.content
            return httpx.Response(200, json={"verification_status": "SUCCESS" if genuine else "FAILURE"})
        if path == "/v2/checkout/orders":
            order_id = f"ORDER-{uuid4().hex[:12].upper()}"  # PayPal never repeats an id
            order = {
                "id": order_id,
                "status": "PAYER_ACTION_REQUIRED",
                "purchase_units": body["purchase_units"],
                "links": [
                    {"rel": "payer-action", "href": f"https://www.sandbox.paypal.com/checkoutnow?token={order_id}"}
                ],
            }
            self.orders[order_id] = order
            return httpx.Response(201, json=order)
        if path.startswith("/v2/checkout/orders/"):
            order = self.orders.get(path.split("/")[4])
            if order is None:
                return httpx.Response(404, json={"name": "RESOURCE_NOT_FOUND"})
            if method == "GET":
                return httpx.Response(200, json=order)
            if self.decline:
                return httpx.Response(
                    422, json={"name": "UNPROCESSABLE_ENTITY", "details": [{"issue": "INSTRUMENT_DECLINED"}]}
                )
            self._capture(order)
            if self.lose_capture_reply:
                raise httpx.ReadTimeout("lost reply")
            return httpx.Response(201, json=order)
        if path == "/v1/payments/payouts":
            if self.fail_payout:
                return httpx.Response(400, json={"name": "VALIDATION_ERROR", "message": "Receiver is not valid"})
            key = body["sender_batch_header"]["sender_batch_id"]
            known = key in self.payouts
            payout = self.payouts.setdefault(key, {"id": f"BATCH-{len(self.payouts) + 1}", "item": "PENDING"})
            if self.lose_payout_reply:
                raise httpx.ReadTimeout("lost reply")
            if known and self.duplicate_batch_error:
                href = f"https://api-m.sandbox.paypal.com/v1/payments/payouts/{payout['id']}"
                return httpx.Response(
                    400, json={"name": "USER_BUSINESS_ERROR", "links": [{"rel": "self", "href": href}]}
                )
            return httpx.Response(
                201, json={"batch_header": {"payout_batch_id": payout["id"], "batch_status": "PENDING"}}
            )
        if path.startswith("/v1/payments/payouts/"):
            payout = next(p for p in self.payouts.values() if p["id"] == path.rsplit("/", 1)[1])
            return httpx.Response(
                200,
                json={
                    "batch_header": {"batch_status": "SUCCESS"},
                    "items": [{"transaction_status": payout["item"]}],
                },
            )
        return httpx.Response(404, json={"message": "unexpected call"})


@pytest.fixture()
def fake_paypal(monkeypatch: pytest.MonkeyPatch) -> FakePayPal:
    fake = FakePayPal()
    monkeypatch.setattr(paypal, "_transport", httpx.MockTransport(fake))
    monkeypatch.setattr(
        config,
        "settings",
        replace(
            config.settings,
            paypal_client_id=CLIENT_ID,
            paypal_client_secret=SECRET,
            paypal_webhook_id="WH-TEST",
            paypal_currency="USD",
            paypal_inr_per_unit=83.0,
            app_base_url="http://localhost:5173",
        ),
    )
    return fake


def _institution_of(email: str) -> int:
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == email))
        assert user is not None and user.institution_id is not None
        return user.institution_id


def _make_released_fdr(number: str, maturity_amount: str = "830000.00") -> int:
    with SessionLocal() as db:
        inst = db.query(Institution).first()
        assert inst is not None
        fdr = Fdr(
            institution_id=inst.id,
            fdr_number=number,
            bank_name="State Bank of India",
            branch="Main Branch",
            ifsc="SBIN0001234",
            amount=Decimal("800000.00"),
            issue_date=date.today() - timedelta(days=500),
            maturity_date=date.today() - timedelta(days=30),
            interest_rate=Decimal("7.00"),
            maturity_amount=Decimal(maturity_amount),
            purpose=Purpose.security_deposit,
            lien_to_aicte=True,
            status=FdrStatus.released,
        )
        db.add(fdr)
        db.commit()
        db.refresh(fdr)
        return fdr.id


def _audit_actions(fdr_id: int | None = None) -> list[str]:
    with SessionLocal() as db:
        stmt = select(AuditLog.action).order_by(AuditLog.id)
        if fdr_id is not None:
            stmt = stmt.where(AuditLog.fdr_id == fdr_id)
        return list(db.scalars(stmt))


def test_config_reports_state_but_never_credentials(
    client: TestClient, admin: dict[str, str], fake_paypal: FakePayPal
) -> None:
    resp = client.get("/api/payments/config", headers=admin)
    assert resp.status_code == 200
    assert resp.json()["enabled"] is True
    assert resp.json()["environment"] == "sandbox"
    assert SECRET not in resp.text and CLIENT_ID not in resp.text


def test_everything_is_disabled_without_credentials(
    client: TestClient, approver: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config, "settings", replace(config.settings, paypal_client_id="", paypal_client_secret=""))
    assert client.get("/api/payments/config", headers=approver).json()["enabled"] is False
    resp = client.post("/api/payments/refund/1", json={"receiver_email": "a@b.co"}, headers=approver)
    assert resp.status_code == 503
    assert "not configured" in resp.json()["detail"].lower()


def test_payments_require_login(client: TestClient) -> None:
    assert client.get("/api/payments").status_code == 401
    assert client.get("/api/payments/config").status_code == 401


def test_shortfall_payment_flow(
    client: TestClient,
    institution_deccan: dict[str, str],
    institution_kaveri: dict[str, str],
    fake_paypal: FakePayPal,
) -> None:
    inst_id = _institution_of("deccan.crest@fdrportal.demo")
    with SessionLocal() as db:
        inst = db.get(Institution, inst_id)
        original = inst.required_deposit
        held = RuleContext.load(db).held_by_institution.get(inst_id, 0.0)
        inst.required_deposit = Decimal(str(held)) + Decimal("830000.00")  # shortfall = Rs 8,30,000
        db.commit()
    try:
        summary = client.get("/api/payments/shortfall", headers=institution_deccan).json()
        assert summary["shortfall"] == 830000.0
        assert summary["outstanding_inr"] == 830000.0
        assert summary["amount_to_charge"] == 10000.0  # 830000 / 83

        # The browser never sends an amount: a body full of fake prices changes nothing.
        order = client.post(
            "/api/payments/shortfall/order",
            json={"institution_id": 999999, "amount": 1},
            headers=institution_deccan,
        )
        assert order.status_code == 201, order.text
        data = order.json()
        assert data["approve_url"].startswith("https://www.sandbox.paypal.com/")
        sent = next(body for _m, path, body in fake_paypal.requests if path == "/v2/checkout/orders")
        assert sent["purchase_units"][0]["amount"] == {"currency_code": "USD", "value": "10000.00"}
        assert sent["payment_source"]["paypal"]["experience_context"]["return_url"].endswith("/payments/return")

        # Another institution cannot capture this order, and cannot tell it exists.
        other = client.post(
            "/api/payments/shortfall/capture", json={"order_id": data["order_id"]}, headers=institution_kaveri
        )
        assert other.status_code == 404

        # Returning from PayPal is not proof: nothing is recorded until PayPal says "approved".
        early = client.post(
            "/api/payments/shortfall/capture", json={"order_id": data["order_id"]}, headers=institution_deccan
        )
        assert early.status_code == 409 and "not been approved" in early.json()["detail"]
        assert fake_paypal.calls("POST", "/capture") == 0

        fake_paypal.approve(data["order_id"])
        captured = client.post(
            "/api/payments/shortfall/capture", json={"order_id": data["order_id"]}, headers=institution_deccan
        )
        assert captured.status_code == 200, captured.text
        item = captured.json()
        assert item["status"] == "completed"
        assert item["paypal_capture_id"] == f"CAPTURE-{data['order_id']}"
        assert item["amount_inr"] == 830000.0

        # Capturing twice is safe and does not call PayPal again.
        calls_before = len(fake_paypal.requests)
        again = client.post(
            "/api/payments/shortfall/capture", json={"order_id": data["order_id"]}, headers=institution_deccan
        )
        assert again.status_code == 200
        assert len(fake_paypal.requests) == calls_before

        after = client.get("/api/payments/shortfall", headers=institution_deccan).json()
        assert after["outstanding_inr"] == 0.0
        assert client.post(
            "/api/payments/shortfall/order", json={}, headers=institution_deccan
        ).status_code == 409

        actions = _audit_actions()
        assert "payment.order_created" in actions and "payment.captured" in actions
        with SessionLocal() as db:
            assert verify_chain(db).intact
    finally:
        with SessionLocal() as db:
            db.get(Institution, inst_id).required_deposit = original
            db.commit()


def test_refund_flow_and_permissions(
    client: TestClient,
    admin: dict[str, str],
    reviewer: dict[str, str],
    approver: dict[str, str],
    auditor: dict[str, str],
    institution_deccan: dict[str, str],
    fake_paypal: FakePayPal,
) -> None:
    fdr_id = _make_released_fdr("TEST-PAYPAL-REF-001")
    body = {"receiver_email": "institution@example.com"}

    # Only the Competent Authority can send a refund.
    for headers in (admin, reviewer, auditor, institution_deccan):
        assert client.post(f"/api/payments/refund/{fdr_id}", json=body, headers=headers).status_code == 403

    assert client.post(
        f"/api/payments/refund/{fdr_id}", json={"receiver_email": "not-an-email"}, headers=approver
    ).status_code == 422

    with SessionLocal() as db:
        unreleased = db.scalar(select(Fdr.id).where(Fdr.status != FdrStatus.released))
    assert client.post(f"/api/payments/refund/{unreleased}", json=body, headers=approver).status_code == 409

    resp = client.post(f"/api/payments/refund/{fdr_id}", json=body, headers=approver)
    assert resp.status_code == 201, resp.text
    item = resp.json()
    assert item["kind"] == "release_refund"
    assert item["status"] == "pending"  # accepted by PayPal is not the same as paid
    assert item["paypal_payout_batch_id"] == "BATCH-1"
    assert item["amount_inr"] == 830000.0
    assert item["amount_charged"] == 10000.0

    payout = next(b for _m, path, b in fake_paypal.requests if path == "/v1/payments/payouts")
    assert payout["sender_batch_header"]["sender_batch_id"].startswith(f"amanat-refund-fdr{fdr_id}-")
    assert payout["items"][0]["receiver"] == "institution@example.com"
    assert payout["items"][0]["amount"] == {"value": "10000.00", "currency": "USD"}

    # A deposit is refunded once.
    assert client.post(f"/api/payments/refund/{fdr_id}", json=body, headers=approver).status_code == 409

    assert "payment.refund_sent" in _audit_actions(fdr_id)
    listed = client.get(f"/api/payments?fdr_id={fdr_id}", headers=auditor).json()
    assert [p["id"] for p in listed] == [item["id"]]
    with SessionLocal() as db:
        assert verify_chain(db).intact


def test_failed_refund_is_recorded_and_can_be_retried(
    client: TestClient, approver: dict[str, str], fake_paypal: FakePayPal
) -> None:
    fdr_id = _make_released_fdr("TEST-PAYPAL-REF-002")
    body = {"receiver_email": "institution@example.com"}

    fake_paypal.fail_payout = True
    failed = client.post(f"/api/payments/refund/{fdr_id}", json=body, headers=approver)
    assert failed.status_code == 502
    assert "Receiver is not valid" in failed.json()["detail"]
    assert SECRET not in failed.text

    with SessionLocal() as db:
        tx = db.scalar(select(PaypalTransaction).where(PaypalTransaction.fdr_id == fdr_id))
        assert tx is not None and tx.status == PaymentStatus.failed
        assert tx.kind == PaymentKind.release_refund
    assert "payment.refund_failed" in _audit_actions(fdr_id)

    fake_paypal.fail_payout = False
    retry = client.post(f"/api/payments/refund/{fdr_id}", json=body, headers=approver)
    assert retry.status_code == 201
    assert retry.json()["status"] == "pending"


def test_bad_credentials_give_a_clear_error(
    client: TestClient, approver: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def reject(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "invalid_client"})

    monkeypatch.setattr(paypal, "_transport", httpx.MockTransport(reject))
    monkeypatch.setattr(
        config, "settings", replace(config.settings, paypal_client_id="x", paypal_client_secret=SECRET)
    )
    fdr_id = _make_released_fdr("TEST-PAYPAL-REF-003")
    resp = client.post(
        f"/api/payments/refund/{fdr_id}", json={"receiver_email": "institution@example.com"}, headers=approver
    )
    assert resp.status_code == 502
    assert "credentials" in resp.json()["detail"].lower()
    assert SECRET not in resp.text


def test_institution_only_sees_its_own_payments(
    client: TestClient,
    institution_deccan: dict[str, str],
    institution_kaveri: dict[str, str],
    admin: dict[str, str],
) -> None:
    deccan = _institution_of("deccan.crest@fdrportal.demo")
    kaveri = _institution_of("kaveri.delta@fdrportal.demo")
    assert deccan != kaveri
    for item in client.get("/api/payments", headers=institution_kaveri).json():
        assert item["institution_id"] == kaveri
    for item in client.get("/api/payments", headers=institution_deccan).json():
        assert item["institution_id"] == deccan
    assert client.get("/api/payments", headers=admin).status_code == 200


# ---------- shortfall edge cases ----------


@pytest.fixture()
def owes(client: TestClient):
    """Give Deccan Crest a fresh shortfall of Rs 8,30,000 with no payments against it."""
    inst_id = _institution_of("deccan.crest@fdrportal.demo")

    def reset(shortfall: str = "830000.00") -> None:
        with SessionLocal() as db:
            held = RuleContext.load(db).held_by_institution.get(inst_id, 0.0)
            db.get(Institution, inst_id).required_deposit = Decimal(str(held)) + Decimal(shortfall)
            db.commit()

    with SessionLocal() as db:
        original = db.get(Institution, inst_id).required_deposit
        db.execute(
            update(PaypalTransaction)
            .where(PaypalTransaction.kind == PaymentKind.shortfall_topup)
            .values(status=PaymentStatus.cancelled)
        )
        db.commit()
    reset()
    yield reset
    with SessionLocal() as db:
        db.get(Institution, inst_id).required_deposit = original
        db.commit()


def _order(client: TestClient, headers: dict[str, str]) -> dict:
    resp = client.post("/api/payments/shortfall/order", json={}, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()


def _capture(client: TestClient, order: dict, headers: dict[str, str]) -> httpx.Response:
    return client.post("/api/payments/shortfall/capture", json={"order_id": order["order_id"]}, headers=headers)


def _status(tx_id: int) -> str:
    with SessionLocal() as db:
        return db.get(PaypalTransaction, tx_id).status.value


def test_clicking_pay_twice_reuses_the_open_order(client, institution_deccan, fake_paypal, owes) -> None:
    first = _order(client, institution_deccan)
    assert _order(client, institution_deccan) == first
    assert fake_paypal.calls("POST", "/v2/checkout/orders") == 1

    # When the amount owed changes, the old order is closed and can no longer be captured.
    owes("415000.00")
    second = _order(client, institution_deccan)
    assert second["order_id"] != first["order_id"]
    fake_paypal.approve(first["order_id"])
    assert _capture(client, first, institution_deccan).status_code == 409
    assert fake_paypal.calls("POST", "/capture") == 0


def test_no_charge_when_the_shortfall_shrinks_during_checkout(client, institution_deccan, fake_paypal, owes) -> None:
    order = _order(client, institution_deccan)
    fake_paypal.approve(order["order_id"])
    owes("100000.00")
    resp = _capture(client, order, institution_deccan)
    assert resp.status_code == 409 and "not charged" in resp.json()["detail"]
    assert fake_paypal.calls("POST", "/capture") == 0
    assert _status(order["transaction_id"]) == "cancelled"


def test_captured_amount_must_match(client, institution_deccan, fake_paypal, owes) -> None:
    order = _order(client, institution_deccan)
    fake_paypal.approve(order["order_id"])
    fake_paypal.capture_value = "1.00"
    assert _capture(client, order, institution_deccan).status_code == 409
    assert _status(order["transaction_id"]) == "failed"
    summary = client.get("/api/payments/shortfall", headers=institution_deccan).json()
    assert summary["paid_via_paypal_inr"] == 0


def test_pending_capture_blocks_a_second_payment_until_settled(
    client, institution_deccan, fake_paypal, owes
) -> None:
    order = _order(client, institution_deccan)
    fake_paypal.approve(order["order_id"])
    fake_paypal.capture_status = "PENDING"
    resp = _capture(client, order, institution_deccan)
    assert resp.status_code == 200 and resp.json()["status"] == "pending"
    summary = client.get("/api/payments/shortfall", headers=institution_deccan).json()
    assert (summary["paid_via_paypal_inr"], summary["pending_inr"], summary["outstanding_inr"]) == (0, 830000, 0)
    assert client.post("/api/payments/shortfall/order", json={}, headers=institution_deccan).status_code == 409

    capture = fake_paypal.orders[order["order_id"]]["purchase_units"][0]["payments"]["captures"][0]
    capture["status"] = "COMPLETED"
    url = f"/api/payments/{order['transaction_id']}/refresh"
    body = client.post(url, headers=institution_deccan).json()
    assert body["status"] == "completed"
    assert [e["label"] for e in body["events"]] == [
        "PayPal order created", "PayPal payment pending", "PayPal payment received",
    ]
    # Money sent back later stops counting as paid.
    capture["status"] = "REFUNDED"
    assert client.post(url, headers=institution_deccan).json()["status"] == "refunded"
    assert client.get("/api/payments/shortfall", headers=institution_deccan).json()["outstanding_inr"] == 830000


def test_declined_card_leaves_the_order_open(client, institution_deccan, fake_paypal, owes) -> None:
    order = _order(client, institution_deccan)
    fake_paypal.approve(order["order_id"])
    fake_paypal.decline = True
    resp = _capture(client, order, institution_deccan)
    assert resp.status_code == 409 and "declined" in resp.json()["detail"]
    assert _status(order["transaction_id"]) == "created"
    assert "paypal.com" in _order(client, institution_deccan)["approve_url"]  # back to PayPal, not a loop
    fake_paypal.decline = False
    assert _capture(client, order, institution_deccan).json()["status"] == "completed"


def test_lost_capture_reply_is_recovered_without_a_second_capture(
    client, institution_deccan, fake_paypal, owes
) -> None:
    order = _order(client, institution_deccan)
    fake_paypal.approve(order["order_id"])
    fake_paypal.lose_capture_reply = True
    assert _capture(client, order, institution_deccan).status_code == 502
    assert _status(order["transaction_id"]) == "created"  # unknown, so not called failed
    assert _capture(client, order, institution_deccan).json()["status"] == "completed"
    assert fake_paypal.calls("POST", "/capture") == 1


def test_cancel_and_expiry(client, institution_deccan, institution_kaveri, fake_paypal, owes) -> None:
    order = _order(client, institution_deccan)
    body = {"order_id": order["order_id"]}
    assert client.post("/api/payments/shortfall/cancel", json=body, headers=institution_kaveri).status_code == 404
    resp = client.post("/api/payments/shortfall/cancel", json=body, headers=institution_deccan)
    assert resp.json()["status"] == "cancelled"

    second = _order(client, institution_deccan)
    del fake_paypal.orders[second["order_id"]]
    assert "expired" in _capture(client, second, institution_deccan).json()["detail"]
    assert _status(second["transaction_id"]) == "cancelled"


def test_cancel_cannot_hide_a_payment_that_went_through(client, institution_deccan, fake_paypal, owes) -> None:
    order = _order(client, institution_deccan)
    fake_paypal.approve(order["order_id"])
    fake_paypal.lose_capture_reply = True
    _capture(client, order, institution_deccan)
    resp = client.post(
        "/api/payments/shortfall/cancel", json={"order_id": order["order_id"]}, headers=institution_deccan
    )
    assert resp.json()["status"] == "completed"


def test_only_one_of_two_racing_confirmations_is_recorded(client, institution_deccan, fake_paypal, owes) -> None:
    order = _order(client, institution_deccan)
    fake_paypal.approve(order["order_id"])
    with SessionLocal() as slow, SessionLocal() as fast:
        stale = slow.get(PaypalTransaction, order["transaction_id"])
        payments.confirm_topup(fast, fast.get(PaypalTransaction, stale.id), None, "webhook")
        fast.commit()
        assert stale.status == PaymentStatus.created  # still holds the old picture
        assert payments.transition(slow, stale, PaymentStatus.cancelled, actor=None, source="test") is False
        slow.rollback()
    with SessionLocal() as db:
        rows = db.scalars(
            select(AuditLog.action).where(
                AuditLog.entity == "payment", AuditLog.entity_id == order["transaction_id"]
            )
        ).all()
    assert sorted(rows) == ["payment.captured", "payment.order_created"]


# ---------- refund edge cases ----------


def _refund(client: TestClient, fdr_id: int, headers: dict[str, str], email: str = "a@example.com") -> httpx.Response:
    return client.post(f"/api/payments/refund/{fdr_id}", json={"receiver_email": email}, headers=headers)


@pytest.mark.parametrize("duplicate_error", [False, True])
def test_lost_payout_reply_never_pays_twice(client, approver, fake_paypal, duplicate_error) -> None:
    fdr_id = _make_released_fdr(f"TEST-PAYPAL-LOST-{duplicate_error}")
    fake_paypal.lose_payout_reply = True
    lost = _refund(client, fdr_id, approver)
    assert lost.status_code == 502 and "cannot be paid twice" in lost.json()["detail"]

    fake_paypal.lose_payout_reply = False
    fake_paypal.duplicate_batch_error = duplicate_error
    assert _refund(client, fdr_id, approver, "other@example.com").status_code == 409
    again = _refund(client, fdr_id, approver)
    assert again.status_code == 201 and again.json()["paypal_payout_batch_id"] == "BATCH-1"
    assert len(fake_paypal.payouts) == 1


def test_payout_settles_or_comes_back(client, approver, auditor, fake_paypal) -> None:
    fdr_id = _make_released_fdr("TEST-PAYPAL-SETTLE")
    first = _refund(client, fdr_id, approver).json()
    url = f"/api/payments/{first['id']}/refresh"
    assert client.post(url, headers=auditor).status_code == 403  # auditors change nothing

    fake_paypal.settle_payout(first["paypal_payout_batch_id"], "UNCLAIMED")
    body = client.post(url, headers=approver).json()
    assert (body["status"], body["provider_status"]) == ("pending", "UNCLAIMED")
    assert _refund(client, fdr_id, approver).status_code == 409

    fake_paypal.settle_payout(first["paypal_payout_batch_id"], "RETURNED")
    assert client.post(url, headers=approver).json()["status"] == "refunded"
    second = _refund(client, fdr_id, approver).json()  # the money came back, so it may be sent again
    fake_paypal.settle_payout(second["paypal_payout_batch_id"], "SUCCESS")
    assert client.post(f"/api/payments/{second['id']}/refresh", headers=approver).json()["status"] == "completed"
    assert _refund(client, fdr_id, approver).status_code == 409


def test_database_refuses_a_second_live_refund(fake_paypal) -> None:
    fdr_id = _make_released_fdr("TEST-PAYPAL-UNIQUE")

    def row(db) -> PaypalTransaction:
        return PaypalTransaction(
            kind=PaymentKind.release_refund, status=PaymentStatus.created, fdr_id=fdr_id,
            institution_id=db.get(Fdr, fdr_id).institution_id, amount_inr=1, currency="USD",
            amount_charged=1, fx_rate=1,
        )

    with SessionLocal() as db:
        db.add(row(db))
        db.flush()
        db.add(row(db))
        with pytest.raises(IntegrityError):
            db.flush()
        db.rollback()


# ---------- reading ----------


def test_payment_detail_is_scoped(
    client, admin, reviewer, institution_deccan, institution_kaveri, fake_paypal, owes
) -> None:
    order = _order(client, institution_deccan)
    url = f"/api/payments/{order['transaction_id']}"
    assert client.get(url, headers=institution_kaveri).status_code == 404
    assert client.post(f"{url}/refresh", headers=institution_kaveri).status_code == 404
    assert client.get(url, headers=institution_deccan).json()["can_refresh"] is True
    assert client.get(url, headers=reviewer).json()["can_refresh"] is False
    listed = client.get("/api/payments?status=created&kind=shortfall_topup", headers=admin).json()
    assert [p["id"] for p in listed] == [order["transaction_id"]]
    for method in ("put", "patch", "delete"):
        assert getattr(client, method)(url, headers=admin).status_code == 405


# ---------- webhooks ----------


def _event(event_id: str, event_type: str, resource: dict) -> bytes:
    body = json.dumps({"id": event_id, "event_type": event_type, "resource": resource})
    return (body[:-1] + ', "spaced"  :  1}').encode()


def _deliver(client: TestClient, raw: bytes, signature: str = "genuine", **override: str) -> httpx.Response:
    headers = {
        "paypal-auth-algo": "SHA256withRSA",
        "paypal-cert-url": "https://api.sandbox.paypal.com/v1/notifications/certs/CERT-1",
        "paypal-transmission-id": "t-1",
        "paypal-transmission-sig": signature,
        "paypal-transmission-time": "2026-01-01T00:00:00Z",
        "content-type": "application/json",
    } | override
    return client.post("/api/payments/webhook", content=raw, headers=headers)


def test_webhook_finishes_a_payment_when_the_payer_never_returns(
    client, institution_deccan, fake_paypal, owes
) -> None:
    order = _order(client, institution_deccan)
    fake_paypal.approve(order["order_id"])
    raw = _event("WH-1", "CHECKOUT.ORDER.APPROVED", {"id": order["order_id"]})
    assert _deliver(client, raw).json() == {"status": "processed"}
    assert _status(order["transaction_id"]) == "completed"
    before = _audit_actions()
    assert _deliver(client, raw).json() == {"status": "duplicate"}
    assert _audit_actions() == before


def test_webhook_content_is_never_trusted(client, institution_deccan, fake_paypal, owes) -> None:
    order = _order(client, institution_deccan)
    # Correctly signed and claiming success, but PayPal's own API says the order is unpaid.
    claim = {"id": "CAP-X", "status": "COMPLETED", "supplementary_data": {"related_ids": {"order_id": order["order_id"]}}}
    assert _deliver(client, _event("WH-2", "PAYMENT.CAPTURE.COMPLETED", claim)).status_code == 200
    assert _status(order["transaction_id"]) == "created"


def test_webhook_rejects_forgeries(client, fake_paypal, monkeypatch) -> None:
    raw = _event("WH-3", "PAYMENT.CAPTURE.COMPLETED", {"id": "X"})
    assert _deliver(client, raw, signature="forged").status_code == 400
    assert _deliver(client, raw, **{"paypal-transmission-sig": ""}).status_code == 400
    assert _deliver(client, raw, **{"paypal-cert-url": "https://evil.example/paypal.com"}).status_code == 400
    assert _deliver(client, b'{"id": "a"}, "webhook_id": "b"').status_code == 400
    assert _deliver(client, b"[]").status_code == 400
    assert _deliver(client, b" " * (300 * 1024)).status_code == 413
    with SessionLocal() as db:
        assert db.scalar(select(PaypalWebhookEvent).where(PaypalWebhookEvent.event_id == "WH-3")) is None
    monkeypatch.setattr(config, "settings", replace(config.settings, paypal_webhook_id=""))
    assert _deliver(client, raw).status_code == 503


def test_webhook_updates_a_payout_and_ignores_strangers(client, approver, fake_paypal) -> None:
    refund = _refund(client, _make_released_fdr("TEST-PAYPAL-HOOK"), approver).json()
    fake_paypal.settle_payout(refund["paypal_payout_batch_id"], "SUCCESS")
    raw = _event("WH-4", "PAYMENT.PAYOUTS-ITEM.SUCCEEDED", {"payout_batch_id": refund["paypal_payout_batch_id"]})
    assert _deliver(client, raw).json() == {"status": "processed"}
    assert _status(refund["id"]) == "completed"
    stranger = _event("WH-5", "PAYMENT.PAYOUTS-ITEM.SUCCEEDED", {"payout_batch_id": "SOMEONE-ELSE"})
    assert _deliver(client, stranger).json() == {"status": "ignored"}


def test_failed_webhook_is_redelivered(client, institution_deccan, fake_paypal, owes) -> None:
    order = _order(client, institution_deccan)
    fake_paypal.approve(order["order_id"])
    fake_paypal.lose_capture_reply = True
    raw = _event("WH-6", "CHECKOUT.ORDER.APPROVED", {"id": order["order_id"]})
    assert _deliver(client, raw).status_code == 502  # PayPal will send it again
    assert _deliver(client, raw).json() == {"status": "processed"}
    assert _status(order["transaction_id"]) == "completed"
    with SessionLocal() as db:
        assert verify_chain(db).intact


# ---------- upgrade ----------


def test_first_version_table_is_upgraded(tmp_path) -> None:
    from sqlalchemy import create_engine, inspect, text

    from app.main import _ensure_schema_columns

    old = create_engine(f"sqlite:///{(tmp_path / 'old.db').as_posix()}")
    with old.begin() as conn:
        conn.execute(text(
            "CREATE TABLE paypal_transactions (id INTEGER PRIMARY KEY, kind TEXT, status TEXT, "
            "institution_id INTEGER, fdr_id INTEGER, provider_status TEXT, paypal_order_id TEXT)"
        ))
        conn.execute(text(
            "INSERT INTO paypal_transactions (id, kind, status, institution_id, fdr_id, provider_status) VALUES "
            "(1, 'shortfall_topup', 'created', 7, NULL, 'CREATED'), (2, 'shortfall_topup', 'created', 7, NULL, 'CREATED'), "
            "(3, 'shortfall_topup', 'completed', 7, NULL, 'COMPLETED'), (4, 'release_refund', 'completed', 7, 9, 'PENDING')"
        ))
    _ensure_schema_columns(old)
    _ensure_schema_columns(old)  # safe to run at every start
    with old.connect() as conn:
        rows = dict(conn.execute(text("SELECT id, status FROM paypal_transactions")).all())
    assert rows == {1: "cancelled", 2: "created", 3: "completed", 4: "pending"}
    assert "ux_paypal_open_order" in {i["name"] for i in inspect(old).get_indexes("paypal_transactions")}
