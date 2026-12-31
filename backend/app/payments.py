"""PayPal payment rules: how a payment moves from started to settled.

Three ideas hold this module together:

  * PayPal is the only witness. A browser redirect or a webhook is just a hint to go and look;
    status is always read back from the PayPal API and compared with what we asked for.
  * One door. `transition` is the only code that changes a payment's status. It checks that the
    move is allowed, applies it once even if two requests race, and writes the audit entry.
  * An unknown outcome is not a failure. After a timeout the row stays open and is retried with
    the same idempotency key, so nobody can be charged or paid twice.

Nothing here touches an FDR. FDRs are issued and held by banks; PayPal only moves a payment.
Callers commit.
"""

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

from fastapi import HTTPException, status
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import config, paypal
from app.audit import write_audit
from app.models import (
    AuditEntity,
    Fdr,
    Institution,
    PaymentKind,
    PaymentStatus,
    PaypalTransaction,
    User,
)
from app.paypal import OrderState, PaypalError
from app.rules import RuleContext, fdr_projected_value

S = PaymentStatus

# PayPal forgets idempotency keys after 30 days; stop reusing one well before that.
_KEY_LIFETIME = timedelta(days=25)

# Late good news is accepted for a top-up (money that arrived is money that arrived).
_ALLOWED: dict[PaymentKind, dict[PaymentStatus, set[PaymentStatus]]] = {
    PaymentKind.shortfall_topup: {
        S.created: {S.pending, S.completed, S.failed, S.cancelled, S.refunded},
        S.pending: {S.completed, S.failed, S.refunded},
        S.completed: {S.refunded},
        S.failed: {S.pending, S.completed},
        S.cancelled: {S.pending, S.completed},
        S.refunded: set(),
    },
    PaymentKind.release_refund: {
        S.created: {S.pending, S.completed, S.failed, S.refunded},
        S.pending: {S.completed, S.failed, S.refunded},
        S.completed: {S.refunded},
        S.failed: set(),
        S.cancelled: set(),
        S.refunded: set(),
    },
}

_ACTIONS: dict[PaymentKind, dict[PaymentStatus, str]] = {
    PaymentKind.shortfall_topup: {
        S.pending: "payment.pending",
        S.completed: "payment.captured",
        S.failed: "payment.failed",
        S.cancelled: "payment.cancelled",
        S.refunded: "payment.reversed",
    },
    PaymentKind.release_refund: {
        S.pending: "payment.refund_sent",
        S.completed: "payment.refund_settled",
        S.failed: "payment.refund_failed",
        S.refunded: "payment.refund_returned",
    },
}


def _conflict(message: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=message)


def _audit(db: Session, tx: PaypalTransaction, action: str, actor: User | None, source: str, **extra: Any) -> None:
    write_audit(
        db,
        actor=actor,
        action=action,
        entity=AuditEntity.payment,
        entity_id=tx.id,
        fdr_id=tx.fdr_id,
        detail={
            "kind": tx.kind,
            "institution_id": tx.institution_id,
            "amount_inr": tx.amount_inr,
            "amount_charged": tx.amount_charged,
            "currency": tx.currency,
            "reference": tx.reference,
            "provider_status": tx.provider_status,
            "source": source,
            **{k: v for k, v in extra.items() if v is not None},
        },
    )


def transition(
    db: Session,
    tx: PaypalTransaction,
    to: PaymentStatus,
    *,
    actor: User | None,
    source: str,
    provider_status: str | None = None,
    reason: str | None = None,
    **ids: Any,
) -> bool:
    """Move a payment to `to`. Returns False, changing nothing, if the move is not allowed any more."""
    values: dict[str, Any] = {k: v for k, v in ids.items() if v is not None}
    if provider_status:
        values["provider_status"] = provider_status[:40]
    if to == tx.status:
        if not provider_status or values["provider_status"] == tx.provider_status:
            return False
        action, sources = "payment.status_updated", {to}
    else:
        action = _ACTIONS[tx.kind].get(to, "")
        sources = {frm for frm, targets in _ALLOWED[tx.kind].items() if to in targets}
        values.update(status=to, failure_reason=reason[:300] if reason else None)
    # Compare-and-set in the database, so of two simultaneous confirmations exactly one wins.
    changed = db.execute(
        update(PaypalTransaction)
        .where(PaypalTransaction.id == tx.id, PaypalTransaction.status.in_(sources))
        .values(**values)
        .execution_options(synchronize_session=False)
    ).rowcount
    db.refresh(tx)
    if not changed:
        return False
    _audit(
        db, tx, action, actor, source,
        paypal_order_id=tx.paypal_order_id,
        paypal_capture_id=tx.paypal_capture_id,
        paypal_payout_batch_id=tx.paypal_payout_batch_id,
        reason=reason,
    )
    return True


# ---------- shortfall top-up (Orders v2) ----------


@dataclass(frozen=True)
class Position:
    shortfall: Decimal
    held: float
    paid: Decimal
    pending: Decimal

    @property
    def outstanding(self) -> Decimal:
        return max(Decimal("0.00"), self.shortfall - self.paid - self.pending)


def position(db: Session, inst: Institution) -> Position:
    ctx = RuleContext.load(db)

    def total(state: PaymentStatus) -> Decimal:
        value = db.scalar(
            select(func.sum(PaypalTransaction.amount_inr)).where(
                PaypalTransaction.institution_id == inst.id,
                PaypalTransaction.kind == PaymentKind.shortfall_topup,
                PaypalTransaction.status == state,
            )
        )
        return Decimal(str(value or 0)).quantize(Decimal("0.01"))

    return Position(
        shortfall=Decimal(str(ctx.shortfall(inst.id))).quantize(Decimal("0.01")),
        held=float(ctx.held_by_institution.get(inst.id, 0.0)),
        paid=total(S.completed),
        pending=total(S.pending),
    )


def _return_url() -> str:
    return f"{config.settings.app_base_url}/payments/return"


def _matches(tx: PaypalTransaction, order: OrderState, amount: Decimal | None, currency: str | None) -> bool:
    reference_ok = tx.reference is None or order.reference == tx.reference
    return reference_ok and amount == Decimal(tx.amount_charged) and currency == tx.currency


def _settle_topup(db: Session, tx: PaypalTransaction, order: OrderState, actor: User | None, source: str) -> None:
    """Record what PayPal says about the order. A capture counts only if it is the one we asked for."""
    if order.capture_id is None:
        if order.status == "VOIDED" and tx.status == S.created:
            transition(db, tx, S.cancelled, actor=actor, source=source, provider_status="VOIDED",
                       reason="PayPal closed the order")
        return
    ids = {"paypal_capture_id": order.capture_id, "payer_email": order.payer_email}
    if not _matches(tx, order, order.capture_amount, order.capture_currency):
        transition(db, tx, S.failed, actor=actor, source=source, provider_status="MISMATCH",
                   reason="The amount or reference PayPal reported does not match this payment. "
                          "It was not credited; the bureau must review it.", **ids)
        return
    provider = order.capture_status or "UNKNOWN"
    target = {
        "COMPLETED": S.completed,
        "PARTIALLY_REFUNDED": S.completed,
        "PENDING": S.pending,
        "REFUNDED": S.refunded,
        "DECLINED": S.failed,
        "FAILED": S.failed,
    }.get(provider)
    if target is not None:
        reason = "PayPal did not complete the payment" if target == S.failed else None
        transition(db, tx, target, actor=actor, source=source, provider_status=provider, reason=reason, **ids)


def _read_order(tx: PaypalTransaction) -> OrderState | None:
    """The order as PayPal has it now, or None if PayPal no longer knows it (it expired)."""
    try:
        return paypal.get_order(str(tx.paypal_order_id))
    except PaypalError as exc:
        if exc.http_status == 404:
            return None
        raise


def _resume_open_order(db: Session, inst: Institution, owed: Decimal, charge: Decimal, actor: User) -> tuple[PaypalTransaction, str] | None:
    tx = db.scalar(
        select(PaypalTransaction).where(
            PaypalTransaction.institution_id == inst.id,
            PaypalTransaction.kind == PaymentKind.shortfall_topup,
            PaypalTransaction.status == S.created,
        )
    )
    if tx is None:
        return None
    order = _read_order(tx)
    if order is not None and order.capture_id:
        _settle_topup(db, tx, order, actor, "resume")
        raise _conflict("Your earlier PayPal payment has already gone through. Refresh to see its status.")
    same_price = (
        Decimal(tx.amount_inr) == owed
        and Decimal(tx.amount_charged) == charge
        and tx.currency == config.settings.paypal_currency
    )
    if order is not None and same_price and tx.approve_url and order.status != "VOIDED":
        if order.status == "APPROVED" and not tx.failure_reason:
            return tx, f"{_return_url()}?token={tx.paypal_order_id}"  # approved, only our capture is missing
        return tx, tx.approve_url
    transition(db, tx, S.cancelled, actor=actor, source="resume",
               reason="The PayPal order expired" if order is None else "Replaced by a new order")
    return None


def start_topup(db: Session, inst: Institution, actor: User) -> tuple[PaypalTransaction, str]:
    """Return the payment to approve: the open one if it is still right, otherwise a new order."""
    owed = position(db, inst).outstanding
    if owed <= 0:
        raise _conflict("No shortfall is outstanding for this institution")
    charge, rate = paypal.inr_to_charge(owed)
    resumed = _resume_open_order(db, inst, owed, charge, actor)
    if resumed is not None:
        return resumed
    db.commit()  # a replaced order is closed before the next network call, so no lock is held during it

    reference = f"AMN-SF-{inst.id}-{uuid4().hex[:10].upper()}"
    order_id, approve_url = paypal.create_order(
        amount=charge,
        currency=config.settings.paypal_currency,
        reference=reference,
        description=f"Security deposit top-up for {inst.name} ({inst.aicte_id})",
        return_url=_return_url(),
        cancel_url=f"{_return_url()}?cancelled=1",
        request_id=reference,
    )
    tx = PaypalTransaction(
        kind=PaymentKind.shortfall_topup,
        status=S.created,
        institution_id=inst.id,
        amount_inr=owed,
        currency=config.settings.paypal_currency,
        amount_charged=charge,
        fx_rate=rate,
        reference=reference,
        approve_url=approve_url,
        paypal_order_id=order_id,
        provider_status="CREATED",
        created_by_id=actor.id,
    )
    db.add(tx)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()  # the order just created is simply never approved, so nothing is charged
        raise _conflict("A PayPal payment is already being started for this institution. Try again.") from exc
    _audit(db, tx, "payment.order_created", actor, "portal", paypal_order_id=order_id)
    return tx, approve_url


def confirm_topup(db: Session, tx: PaypalTransaction, actor: User | None, source: str) -> None:
    """Capture an approved order and record the verified result. Safe to call any number of times."""
    if tx.status == S.pending:
        refresh(db, tx, actor, source)
        return
    if tx.status != S.created:
        if tx.status in (S.completed, S.refunded):
            return
        raise _conflict(tx.failure_reason or "This payment was cancelled. Start a new one.")

    order = _read_order(tx)
    if order is None:
        transition(db, tx, S.cancelled, actor=actor, source=source, reason="The PayPal order expired")
        raise _conflict("This PayPal order has expired and you were not charged. Start a new payment.")
    if order.capture_id is None:
        if order.status != "APPROVED":
            raise _conflict("This payment has not been approved in PayPal yet, so you were not charged.")
        if not _matches(tx, order, order.amount, order.currency):
            transition(db, tx, S.failed, actor=actor, source=source, provider_status="MISMATCH",
                       reason="The PayPal order does not match this payment, so it was not captured")
            raise _conflict(str(tx.failure_reason))
        if Decimal(tx.amount_inr) > position(db, tx.institution).outstanding:
            transition(db, tx, S.cancelled, actor=actor, source=source,
                       reason="The shortfall changed before the payment was captured")
            raise _conflict("The shortfall changed while you were paying, so you were not charged. Check the new amount.")
        try:
            paypal.capture_order(order.order_id, request_id=f"capture-{order.order_id}")
        except PaypalError as exc:
            if exc.outcome_unknown:
                raise
            if exc.issue != "ORDER_ALREADY_CAPTURED":
                tx.failure_reason = str(exc.detail)[:300]  # still open: the payer may choose another card
                _audit(db, tx, "payment.declined", actor, source, paypal_order_id=tx.paypal_order_id,
                       reason=tx.failure_reason)
                raise _conflict("PayPal declined this payment method and you were not charged. "
                                "Try again with another one.") from exc
        order = paypal.get_order(str(tx.paypal_order_id))
    _settle_topup(db, tx, order, actor, source)
    if tx.status in (S.failed, S.created):
        raise _conflict(tx.failure_reason or "PayPal has not confirmed the payment yet. Check its status in a minute.")


def cancel_topup(db: Session, tx: PaypalTransaction, actor: User) -> None:
    """The payer pressed cancel. Look first: a payment that did go through cannot be cancelled."""
    if tx.status != S.created:
        return
    refresh(db, tx, actor, "return")
    if tx.status == S.created:
        transition(db, tx, S.cancelled, actor=actor, source="return", reason="Cancelled on the PayPal page")


# ---------- release refund (Payouts) ----------


def _live_refund(db: Session, fdr: Fdr) -> PaypalTransaction | None:
    return db.scalar(
        select(PaypalTransaction).where(
            PaypalTransaction.kind == PaymentKind.release_refund,
            PaypalTransaction.fdr_id == fdr.id,
            PaypalTransaction.status.in_([S.created, S.pending, S.completed]),
        )
    )


def send_refund(db: Session, fdr: Fdr, receiver_email: str, actor: User) -> PaypalTransaction:
    """Send the settlement transfer for a released deposit, at most once.

    The row, with its idempotency key, is committed *before* PayPal is called. If the reply is
    lost, the next attempt finds the row and repeats the same request instead of a new one.
    """
    tx = _live_refund(db, fdr)
    if tx is not None:
        if tx.status != S.created or tx.paypal_payout_batch_id:
            raise _conflict("This deposit has already been refunded")
        if (tx.receiver_email or "").lower() != receiver_email.lower():
            raise _conflict(f"An earlier refund to {tx.receiver_email} is still unconfirmed. "
                            "Send to the same address to finish it safely.")
        if config.utcnow() - tx.created_at > _KEY_LIFETIME:
            raise _conflict("The earlier refund attempt is too old to repeat safely. "
                            "Check the PayPal dashboard before sending anything.")
    else:
        amount = fdr.maturity_amount if fdr.maturity_amount is not None else fdr_projected_value(fdr)
        charge, rate = paypal.inr_to_charge(amount)
        tx = PaypalTransaction(
            kind=PaymentKind.release_refund,
            status=S.created,
            institution_id=fdr.institution_id,
            fdr_id=fdr.id,
            amount_inr=Decimal(str(amount)),
            currency=config.settings.paypal_currency,
            amount_charged=charge,
            fx_rate=rate,
            reference=f"amanat-refund-fdr{fdr.id}-{uuid4().hex[:10]}",
            receiver_email=receiver_email,
            created_by_id=actor.id,
        )
        db.add(tx)
        try:
            db.flush()
        except IntegrityError as exc:
            db.rollback()
            raise _conflict("A refund for this deposit is already in progress") from exc
        _audit(db, tx, "payment.refund_started", actor, "portal", receiver_email=receiver_email)
        db.commit()

    try:
        result = paypal.create_payout(
            batch_id=str(tx.reference),
            item_id=f"fdr-{fdr.id}",
            receiver_email=str(tx.receiver_email),
            amount=Decimal(tx.amount_charged),
            currency=tx.currency,
            note=f"Refund of security deposit FDR {fdr.fdr_number} ({fdr.institution.name})",
        )
    except PaypalError as exc:
        if exc.outcome_unknown:
            tx.failure_reason = "PayPal did not confirm the refund. Send it again: it cannot be paid twice."
            raise PaypalError(tx.failure_reason, outcome_unknown=True) from exc
        transition(db, tx, S.failed, actor=actor, source="portal", reason=str(exc.detail))
        raise
    # Accepted is not paid: PayPal processes payouts afterwards, so this is only "pending".
    transition(db, tx, S.pending, actor=actor, source="portal", provider_status=result["batch_status"],
               paypal_payout_batch_id=result["payout_batch_id"])
    return tx


def _refresh_refund(db: Session, tx: PaypalTransaction, actor: User | None, source: str) -> None:
    if not tx.paypal_payout_batch_id:
        raise _conflict("PayPal has not confirmed this refund. Send it again from the deposit page.")
    payout = paypal.get_payout(tx.paypal_payout_batch_id)
    provider = payout.item_status or payout.batch_status
    if provider in ("FAILED", "BLOCKED", "DENIED", "CANCELED"):
        target = S.failed
    elif provider in ("RETURNED", "REFUNDED", "REVERSED"):
        target = S.refunded
    elif payout.item_status == "SUCCESS":
        target = S.completed
    else:  # PENDING, PROCESSING, UNCLAIMED, ONHOLD: the money has not arrived
        target = S.pending
    reason = None
    if target == S.failed:
        reason = payout.error or f"PayPal reported the refund as {provider}"
    transition(db, tx, target, actor=actor, source=source, provider_status=provider, reason=reason)


# ---------- both ----------


def can_refresh(tx: PaypalTransaction) -> bool:
    if tx.kind == PaymentKind.release_refund:
        return bool(tx.paypal_payout_batch_id) and tx.status in (S.pending, S.completed)
    return bool(tx.paypal_order_id) and tx.status in (S.created, S.pending, S.completed)


def refresh(db: Session, tx: PaypalTransaction, actor: User | None, source: str) -> None:
    """Read the payment back from PayPal and record what changed. Never moves money."""
    if tx.kind == PaymentKind.release_refund:
        _refresh_refund(db, tx, actor, source)
        return
    order = _read_order(tx)
    if order is None:
        if tx.status == S.created:
            transition(db, tx, S.cancelled, actor=actor, source=source, reason="The PayPal order expired")
        return
    _settle_topup(db, tx, order, actor, source)


def find_for_event(db: Session, resource: dict[str, Any]) -> PaypalTransaction | None:
    """Match a webhook's resource (order, capture, refund, payout batch or item) to one of our payments."""
    header = resource.get("batch_header") or {}
    related = (resource.get("supplementary_data") or {}).get("related_ids") or {}
    orders = [resource.get("id"), related.get("order_id")]
    batches = [resource.get("payout_batch_id"), header.get("payout_batch_id")]
    references = [
        resource.get("custom_id"),
        resource.get("sender_batch_id"),
        (header.get("sender_batch_header") or {}).get("sender_batch_id"),
    ]
    for column, values in (
        (PaypalTransaction.paypal_order_id, orders),
        (PaypalTransaction.paypal_capture_id, [resource.get("id"), related.get("capture_id")]),
        (PaypalTransaction.paypal_payout_batch_id, batches),
        (PaypalTransaction.reference, references),
    ):
        wanted = [str(v) for v in values if v]
        if wanted:
            tx = db.scalar(select(PaypalTransaction).where(column.in_(wanted)).order_by(PaypalTransaction.id.desc()))
            if tx is not None:
                return tx
    return None
