"""Decide what each payment means, and keep a history that shows tampering."""
import hashlib
import json
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import Entry, Message, Order, Project, now
from .providers import Payment

START = "0" * 64
COIN_TOLERANCE = Decimal("0.005")  # network rounding: half a percent
MISSING_AFTER = timedelta(hours=1)
DELIVER = {"paid", "overpaid"}  # states in which goods may be released
SETTLED = DELIVER | {"refunded"}


def lock(db: Session, project_id: str) -> Project:
    """Hold the project row until commit, so its messages are judged one at a time."""
    return db.execute(select(Project).where(Project.id == project_id).with_for_update()).scalar_one()


def _hash(project_id, number, reference, at, kind, detail, previous) -> str:
    line = json.dumps([project_id, number, reference, at, kind, detail, previous], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(line.encode()).hexdigest()


def write(db: Session, project_id: str, reference: str | None, kind: str, detail: str) -> Entry:
    last = db.scalars(select(Entry).where(Entry.project_id == project_id).order_by(Entry.number.desc()).limit(1)).first()
    number, previous, at = (last.number + 1 if last else 1), (last.hash if last else START), now().isoformat()
    entry = Entry(project_id=project_id, number=number, reference=reference, at=at, kind=kind, detail=detail,
                  previous=previous, hash=_hash(project_id, number, reference, at, kind, detail, previous))
    db.add(entry)
    db.flush()
    return entry


def check_history(db: Session, project_id: str) -> dict:
    """Recompute every hash. Reports the first line that was changed, removed or moved."""
    previous, count = START, 0
    for e in db.scalars(select(Entry).where(Entry.project_id == project_id).order_by(Entry.number)):
        count += 1
        if e.number != count or e.previous != previous or e.hash != _hash(project_id, e.number, e.reference, e.at, e.kind, e.detail, e.previous):
            return {"intact": False, "broken_at": count}
        previous = e.hash
    return {"intact": True, "lines": count, "latest_hash": previous}


def _short(value: str) -> str:
    text = format(Decimal(value), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def judge(order: Order | None, p: Payment) -> tuple[str, str]:
    """Return a verdict and the reason, in words a shop owner can act on."""
    if p.outcome == "ignored":
        return "ignored", "Not a payment message."
    if order is None:
        return "unknown_order", f"No order called {p.reference or '(none given)'}. Do not deliver anything."
    if p.outcome == "pending":
        return "pending", "The provider has not confirmed this payment yet."
    if p.outcome == "failed":
        return "failed", "The payment failed or expired."
    if p.outcome == "refunded":
        full = Decimal(p.amount) >= Decimal(order.amount)
        return ("refunded", "The money went back to the customer.") if full else ("part_refunded", f"{p.amount} {p.currency.upper()} went back to the customer.")
    if order.paid_by == p.payment_id:
        return "repeat", "Confirms a payment that was already counted."
    if order.paid_by:
        return "paid_twice", "This order was already paid by another payment. Refund one of them."
    if p.currency != order.currency:
        return "wrong_currency", f"Expected {order.currency.upper()}, received {p.currency.upper()}."

    asked, got = Decimal(order.amount), Decimal(p.amount)
    if got < asked:
        return "underpaid", f"Expected {order.amount} {order.currency.upper()}, received {p.amount}."
    if p.coin_asked is not None:
        coin_asked, coin_got = Decimal(p.coin_asked), Decimal(p.coin_received or 0)
        if coin_asked <= 0 or coin_got < coin_asked * (1 - COIN_TOLERANCE):
            return "underpaid", f"Asked for {_short(p.coin_asked)} {p.coin.upper()}, received {_short(p.coin_received or '0')}."
        if coin_got > coin_asked * (1 + COIN_TOLERANCE):
            return "overpaid", f"Asked for {_short(p.coin_asked)} {p.coin.upper()}, received {_short(p.coin_received)}. Deliver, then return the difference."
    if got > asked:
        return "overpaid", f"Expected {order.amount} {order.currency.upper()}, received {p.amount}. Deliver, then return the difference."
    return "paid", "The full amount arrived. Safe to deliver."


def apply(db: Session, project_id: str, order: Order | None, p: Payment) -> tuple[str, str]:
    verdict, reason = judge(order, p)
    if order is not None:
        if verdict in DELIVER:
            order.state, order.paid_by = verdict, p.payment_id
        elif verdict == "refunded" and order.paid_by == p.payment_id:
            order.state = "refunded"
        elif verdict in ("underpaid", "wrong_currency", "failed", "pending") and order.state not in SETTLED:
            # A late or lesser message never undoes a settled order.
            order.state = verdict
    if verdict != "ignored":
        write(db, project_id, p.reference, verdict, f"{p.provider}: {reason}")
    return verdict, reason


def receive(db: Session, project_id: str, p: Payment) -> tuple[str, str]:
    lock(db, project_id)
    seen = db.scalars(select(Message).where(Message.project_id == project_id, Message.provider == p.provider, Message.message_id == p.message_id)).first()
    if seen:
        return "already_seen", "This exact message was handled before. Nothing changed."
    order = find(db, project_id, p.reference)
    if order is None and p.outcome == "refunded":
        # Refunds often arrive without the order reference, so match on the payment.
        order = db.scalars(select(Order).where(Order.project_id == project_id, Order.paid_by == p.payment_id)).first()
        p.reference = order.reference if order else p.reference
    verdict, reason = apply(db, project_id, order, p)
    db.add(Message(project_id=project_id, provider=p.provider, message_id=p.message_id, reference=p.reference, payment=p.json(), verdict=verdict))
    return verdict, reason


def find(db: Session, project_id: str, reference: str | None) -> Order | None:
    if not reference:
        return None
    return db.scalars(select(Order).where(Order.project_id == project_id, Order.reference == reference)).first()


def expect(db: Session, project_id: str, reference: str, amount: str, currency: str) -> tuple[Order, bool]:
    """Register an order. Payments that arrived first are judged now."""
    lock(db, project_id)
    order = find(db, project_id, reference)
    if order:
        return order, False
    order = Order(project_id=project_id, reference=reference, amount=amount, currency=currency, state="waiting", created_at=now())
    db.add(order)
    db.flush()
    write(db, project_id, reference, "expected", f"Waiting for {amount} {currency.upper()}.")
    early = select(Message).where(Message.project_id == project_id, Message.reference == reference, Message.verdict == "unknown_order").order_by(Message.id)
    for message in db.scalars(early).all():
        payment = Payment(**json.loads(message.payment))
        message.verdict, _ = apply(db, project_id, order, payment)
    return order, True


def state_of(order: Order) -> str:
    created = order.created_at if order.created_at.tzinfo else order.created_at.replace(tzinfo=now().tzinfo)
    return "missing" if order.state == "waiting" and now() - created > MISSING_AFTER else order.state
