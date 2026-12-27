"""Check that a message is real, then translate it into one common shape."""
import hashlib
import hmac
import json
import time
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation

STRIPE_TOLERANCE_SECONDS = 300
NO_DECIMALS = set("bif clp djf gnf jpy kmf krw mga pyg rwf ugx vnd vuv xaf xof xpf".split())
THREE_DECIMALS = set("bhd jod kwd omr tnd".split())


class Rejected(Exception):
    """The message is not genuine or cannot be read."""


@dataclass
class Payment:
    provider: str
    message_id: str
    payment_id: str
    reference: str | None
    outcome: str  # paid, pending, failed, refunded, ignored
    amount: str
    currency: str
    # Crypto only: what was asked for and what arrived, in the coin itself.
    coin: str | None = None
    coin_asked: str | None = None
    coin_received: str | None = None

    def json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True)


def money(value) -> Decimal:
    try:
        number = Decimal(str(value))
    except InvalidOperation as error:
        raise Rejected("unreadable_amount") from error
    if not number.is_finite() or number < 0:
        raise Rejected("unreadable_amount")
    return number


class _Number(str):
    """Keeps a number exactly as it was written, so it signs the same way."""


def _load(body: bytes, **options) -> dict:
    try:
        data = json.loads(body, **options)
    except (ValueError, RecursionError) as error:
        raise Rejected("unreadable") from error
    if not isinstance(data, dict):
        raise Rejected("unreadable")
    return data


def sorted_json(value) -> str:
    """JSON with sorted keys and no spaces, matching JSON.stringify on sorted data."""
    if isinstance(value, _Number):
        return str(value)
    if isinstance(value, dict):
        return "{" + ",".join(f"{json.dumps(k, ensure_ascii=False)}:{sorted_json(value[k])}" for k in sorted(value)) + "}"
    if isinstance(value, list):
        return "[" + ",".join(map(sorted_json, value)) + "]"
    return json.dumps(value, ensure_ascii=False)


def _same(expected: str, given: str) -> bool:
    return hmac.compare_digest(expected.encode(), given.encode())


def stripe(body: bytes, headers, secret: str, clock=time.time) -> Payment:
    parts = [p.strip().split("=", 1) for p in headers.get("stripe-signature", "").split(",") if "=" in p]
    stamp = next((v for k, v in parts if k == "t"), "")
    signatures = [v for k, v in parts if k == "v1"]
    if not (stamp.isascii() and stamp.isdigit()) or len(stamp) > 12 or not signatures:
        raise Rejected("no_signature")
    expected = hmac.new(secret.encode(), stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    if not any(_same(expected, s) for s in signatures):
        raise Rejected("bad_signature")
    if abs(clock() - int(stamp)) > STRIPE_TOLERANCE_SECONDS:
        raise Rejected("too_old")

    event = _load(body)
    kind = event.get("type", "")
    data = event.get("data")
    item = data.get("object") if isinstance(data, dict) else None
    if not event.get("id") or not isinstance(item, dict):
        raise Rejected("unreadable")
    currency = str(item.get("currency") or "").lower()
    metadata = item.get("metadata") or {}

    amount, outcome = 0, "ignored"
    if kind in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
        amount = item.get("amount_total") or 0
        outcome = "paid" if item.get("payment_status") == "paid" else "pending"
    elif kind == "checkout.session.async_payment_failed":
        amount, outcome = item.get("amount_total") or 0, "failed"
    elif kind == "charge.refunded":
        amount, outcome = item.get("amount_refunded") or 0, "refunded"

    places = 0 if currency in NO_DECIMALS else 3 if currency in THREE_DECIMALS else 2
    reference = item.get("client_reference_id") or metadata.get("order_id")
    return Payment("stripe", str(event["id"]), str(item.get("payment_intent") or item.get("id")),
                   str(reference) if reference else None, outcome,
                   str(money(amount).scaleb(-places)), currency)


NOWPAYMENTS_OUTCOMES = {"finished": "paid", "partially_paid": "paid", "failed": "failed", "expired": "failed", "refunded": "refunded"}


def nowpayments(body: bytes, headers, secret: str) -> Payment:
    given = headers.get("x-nowpayments-sig", "")
    if not given:
        raise Rejected("no_signature")
    data = _load(body, parse_float=_Number, parse_int=_Number)
    expected = hmac.new(secret.encode(), sorted_json(data).encode(), hashlib.sha512).hexdigest()
    if not _same(expected, given.lower()):
        raise Rejected("bad_signature")
    payment_id, status = data.get("payment_id"), str(data.get("payment_status", ""))
    if not payment_id or not status:
        raise Rejected("unreadable")
    received = str(money(data.get("actually_paid") or 0))
    reference = data.get("order_id")
    # NOWPayments sends no message id, so the payment, its status and the amount identify it.
    return Payment("nowpayments", f"{payment_id}:{status}:{received}", str(payment_id),
                   str(reference) if reference else None, NOWPAYMENTS_OUTCOMES.get(status, "pending"),
                   str(money(data.get("price_amount") or 0)), str(data.get("price_currency") or "").lower(),
                   str(data.get("pay_currency") or "").lower(), str(money(data.get("pay_amount") or 0)), received)


PROVIDERS = {"stripe": stripe, "nowpayments": nowpayments}
