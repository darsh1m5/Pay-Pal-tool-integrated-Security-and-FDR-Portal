"""PayPal sandbox endpoints: pay a shortfall, refund a release, payment history and the webhook.

Amounts are always computed on the server from the register; the browser never supplies a price or
a status. The rules live in `app.payments`; this module handles access, input and output.
"""

import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app import config, payments, paypal
from app.audit import action_label
from app.db import get_db
from app.models import (
    AuditEntity,
    AuditLog,
    FdrStatus,
    Institution,
    PaymentKind,
    PaymentStatus,
    PaypalTransaction,
    PaypalWebhookEvent,
    Role,
    User,
)
from app.paypal import PaypalError
from app.routers.fdrs import load_fdr
from app.schemas import (
    PaymentCaptureIn,
    PaymentDetail,
    PaymentEvent,
    PaymentItem,
    PaymentOrderOut,
    PaypalConfigOut,
    RefundIn,
    ShortfallOrderIn,
    ShortfallSummary,
)
from app.security import AdminOrInstitutionUser, ApproverUser, CurrentUser, require_role

logger = logging.getLogger("fdr_portal")

router = APIRouter(prefix="/payments", tags=["payments"])

# PayPal calls this one: no login, authenticated by its signature instead.
webhook_router = APIRouter(prefix="/payments", tags=["payments"])

Db = Annotated[Session, Depends(get_db)]


def _serialize(tx: PaypalTransaction) -> PaymentItem:
    return PaymentItem(
        id=tx.id,
        reference=tx.reference,
        kind=tx.kind,
        status=tx.status,
        institution_id=tx.institution_id,
        institution_name=tx.institution.name if tx.institution else "",
        fdr_id=tx.fdr_id,
        fdr_number=tx.fdr.fdr_number if tx.fdr else None,
        amount_inr=float(tx.amount_inr),
        currency=tx.currency,
        amount_charged=float(tx.amount_charged),
        fx_rate=float(tx.fx_rate),
        paypal_order_id=tx.paypal_order_id,
        paypal_capture_id=tx.paypal_capture_id,
        paypal_payout_batch_id=tx.paypal_payout_batch_id,
        provider_status=tx.provider_status,
        receiver_email=tx.receiver_email,
        payer_email=tx.payer_email,
        failure_reason=tx.failure_reason,
        created_by=tx.created_by.name if tx.created_by else None,
        created_at=tx.created_at,
        updated_at=tx.updated_at,
    )


def _load_tx(db: Session, tx_id: int, user: User) -> PaypalTransaction:
    tx = db.scalar(
        select(PaypalTransaction)
        .options(
            selectinload(PaypalTransaction.institution),
            selectinload(PaypalTransaction.fdr),
            selectinload(PaypalTransaction.created_by),
        )
        .where(PaypalTransaction.id == tx_id)
    )
    # Same answer for "unknown" and "someone else's", so ids cannot be probed.
    if tx is None or (user.role == Role.institution and tx.institution_id != user.institution_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found")
    return tx


def _load_order(db: Session, order_id: str, user: User) -> PaypalTransaction:
    tx_id = db.scalar(
        select(PaypalTransaction.id).where(
            PaypalTransaction.paypal_order_id == order_id,
            PaypalTransaction.kind == PaymentKind.shortfall_topup,
        )
    )
    return _load_tx(db, tx_id or 0, user)


@contextmanager
def _committing(db: Session) -> Iterator[None]:
    """Commit on success, and also when the answer is an error the user must see.

    A declined or expired payment is still a fact worth recording. Unexpected errors roll back.
    """
    try:
        yield
    except HTTPException:
        db.commit()
        raise
    db.commit()


def _scoped_institution(db: Session, user: User, institution_id: int | None) -> Institution:
    """Institutions are locked to their own record; bureau users must name one."""
    target = user.institution_id if user.role == Role.institution else institution_id
    if target is None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="institution_id is required")
    inst = db.get(Institution, target)
    if inst is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Institution not found")
    return inst


@router.get("/config", response_model=PaypalConfigOut)
def paypal_config(user: CurrentUser) -> PaypalConfigOut:
    # Never returns credentials: only whether PayPal is switched on and how amounts are converted.
    return PaypalConfigOut(
        enabled=paypal.is_configured(),
        currency=config.settings.paypal_currency,
        inr_per_unit=config.settings.paypal_inr_per_unit,
        webhooks_enabled=paypal.is_configured() and bool(config.settings.paypal_webhook_id),
    )


@router.get("/shortfall", response_model=ShortfallSummary)
def shortfall_summary(db: Db, user: CurrentUser, institution_id: int | None = None) -> ShortfallSummary:
    inst = _scoped_institution(db, user, institution_id)
    now = payments.position(db, inst)
    charge = paypal.inr_to_charge(now.outstanding)[0] if now.outstanding > 0 else Decimal("0")
    return ShortfallSummary(
        institution_id=inst.id,
        required_deposit=float(inst.required_deposit),
        held=now.held,
        shortfall=float(now.shortfall),
        paid_via_paypal_inr=float(now.paid),
        pending_inr=float(now.pending),
        outstanding_inr=float(now.outstanding),
        currency=config.settings.paypal_currency,
        amount_to_charge=float(charge),
    )


@router.post("/shortfall/order", response_model=PaymentOrderOut, status_code=status.HTTP_201_CREATED)
def create_shortfall_order(body: ShortfallOrderIn, db: Db, user: AdminOrInstitutionUser) -> PaymentOrderOut:
    paypal.require_configured()
    inst = _scoped_institution(db, user, body.institution_id)
    with _committing(db):
        tx, approve_url = payments.start_topup(db, inst, user)
    return PaymentOrderOut(transaction_id=tx.id, order_id=str(tx.paypal_order_id), approve_url=approve_url)


@router.post("/shortfall/capture", response_model=PaymentItem)
def capture_shortfall(body: PaymentCaptureIn, db: Db, user: AdminOrInstitutionUser) -> PaymentItem:
    paypal.require_configured()
    tx = _load_order(db, body.order_id, user)
    with _committing(db):
        payments.confirm_topup(db, tx, user, "return")
    return _serialize(tx)


@router.post("/shortfall/cancel", response_model=PaymentItem)
def cancel_shortfall(body: PaymentCaptureIn, db: Db, user: AdminOrInstitutionUser) -> PaymentItem:
    paypal.require_configured()
    tx = _load_order(db, body.order_id, user)
    with _committing(db):
        payments.cancel_topup(db, tx, user)
    return _serialize(tx)


@router.post("/refund/{fdr_id}", response_model=PaymentItem, status_code=status.HTTP_201_CREATED)
def refund_release(fdr_id: int, body: RefundIn, db: Db, user: ApproverUser) -> PaymentItem:
    """Competent Authority sends the refund for a deposit that has already been sanctioned for release."""
    paypal.require_configured()
    fdr = load_fdr(db, fdr_id, user)
    if fdr.status != FdrStatus.released:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only a released deposit can be refunded. Sanction the release first.",
        )
    with _committing(db):
        tx = payments.send_refund(db, fdr, body.receiver_email, user)
    return _serialize(tx)


@router.get("", response_model=list[PaymentItem])
def list_payments(
    db: Db,
    user: CurrentUser,
    fdr_id: int | None = None,
    institution_id: int | None = None,
    kind: PaymentKind | None = None,
    status: PaymentStatus | None = None,
) -> list[PaymentItem]:
    stmt = (
        select(PaypalTransaction)
        .options(
            selectinload(PaypalTransaction.institution),
            selectinload(PaypalTransaction.fdr),
            selectinload(PaypalTransaction.created_by),
        )
        .order_by(PaypalTransaction.id.desc())
    )
    if user.role == Role.institution:
        stmt = stmt.where(PaypalTransaction.institution_id == user.institution_id)
    elif institution_id is not None:
        stmt = stmt.where(PaypalTransaction.institution_id == institution_id)
    if fdr_id is not None:
        stmt = stmt.where(PaypalTransaction.fdr_id == fdr_id)
    if kind is not None:
        stmt = stmt.where(PaypalTransaction.kind == kind)
    if status is not None:
        stmt = stmt.where(PaypalTransaction.status == status)
    return [_serialize(tx) for tx in db.scalars(stmt).all()]


# Roles that may act on payments. Reviewers and auditors can read them but change nothing.
_PAYMENT_ROLES = (Role.admin, Role.approver, Role.institution)
PaymentUser = Annotated[User, Depends(require_role(*_PAYMENT_ROLES))]


def _detail(db: Session, tx: PaypalTransaction, user: User) -> PaymentDetail:
    history = db.scalars(
        select(AuditLog)
        .options(selectinload(AuditLog.actor))
        .where(AuditLog.entity == AuditEntity.payment, AuditLog.entity_id == tx.id)
        .order_by(AuditLog.id)
    ).all()
    return PaymentDetail(
        **_serialize(tx).model_dump(),
        can_refresh=user.role in _PAYMENT_ROLES and paypal.is_configured() and payments.can_refresh(tx),
        events=[
            PaymentEvent(
                at=row.at,
                label=action_label(row.action),
                actor=row.actor.name if row.actor else None,
                source=row.detail.get("source"),
            )
            for row in history
        ],
    )


@router.get("/{payment_id}", response_model=PaymentDetail)
def payment_detail(payment_id: int, db: Db, user: CurrentUser) -> PaymentDetail:
    return _detail(db, _load_tx(db, payment_id, user), user)


@router.post("/{payment_id}/refresh", response_model=PaymentDetail)
def refresh_payment(payment_id: int, db: Db, user: PaymentUser) -> PaymentDetail:
    """Ask PayPal for the current status. Useful where webhooks cannot reach the server."""
    paypal.require_configured()
    tx = _load_tx(db, payment_id, user)
    if payments.can_refresh(tx):
        with _committing(db):
            payments.refresh(db, tx, user, "status check")
    return _detail(db, tx, user)


_MAX_EVENT_BYTES = 256 * 1024


async def _raw_event(request: Request) -> bytes:
    """The body exactly as received (the signature covers the bytes), with a size limit."""
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > _MAX_EVENT_BYTES:
            raise HTTPException(status_code=413, detail="Event too large")
    return bytes(raw)


@webhook_router.post("/webhook", include_in_schema=False)
def paypal_webhook(request: Request, db: Db, raw: Annotated[bytes, Depends(_raw_event)]) -> dict[str, str]:
    """Signed notification from PayPal.

    The event only says *which* payment to look at. Its status is then read from the PayPal API,
    so late, repeated or out-of-order events cannot record anything false. Any error answer makes
    PayPal deliver the event again.
    """
    if not (paypal.is_configured() and config.settings.paypal_webhook_id):
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Webhooks are not configured")
    try:
        event: Any = json.loads(raw)
    except ValueError:
        event = None
    event_id = event.get("id") if isinstance(event, dict) else None
    if not isinstance(event_id, str) or not 0 < len(event_id) <= 64:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Not a PayPal event")
    if not paypal.verify_webhook(request.headers, raw):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid webhook signature")
    if db.scalar(select(PaypalWebhookEvent.id).where(PaypalWebhookEvent.event_id == event_id)):
        return {"status": "duplicate"}

    event_type = str(event.get("event_type") or "")[:80]
    resource = event.get("resource")
    tx = payments.find_for_event(db, resource) if isinstance(resource, dict) else None
    if tx is not None:
        try:
            if event_type == "CHECKOUT.ORDER.APPROVED":
                # The payer pressed "Pay now" but may have closed the tab before returning to Amanat.
                if tx.status == PaymentStatus.created:
                    payments.confirm_topup(db, tx, None, "webhook")
            elif tx.kind == PaymentKind.shortfall_topup or tx.paypal_payout_batch_id:
                payments.refresh(db, tx, None, "webhook")
            else:  # the payout's own reply has not been stored yet; ask PayPal to deliver this again
                raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Try again later")
        except PaypalError:
            db.rollback()
            raise
        except HTTPException as exc:
            if exc.status_code != status.HTTP_409_CONFLICT:
                raise
            logger.info("PayPal event %s: %s", event_id, exc.detail)  # refused for a recorded reason
    db.add(PaypalWebhookEvent(event_id=event_id, event_type=event_type, transaction_id=tx.id if tx else None))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return {"status": "duplicate"}
    return {"status": "processed" if tx else "ignored"}
