"""HTTP API."""
import hashlib
import logging
import os
import re
import secrets
import threading
from decimal import Decimal
from pathlib import Path
from typing import Annotated

from cryptography.fernet import Fernet
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool

from . import guard
from .db import Entry, NotConfigured, Order, Project, Rejection, connect, now
from .providers import PROVIDERS, Rejected

log = logging.getLogger("kudiguard")
MAX_BODY = 64 * 1024
STATIC = Path(__file__).parent / "static"


class NewOrder(BaseModel):
    reference: str = Field(min_length=1, max_length=120)
    amount: Decimal = Field(gt=0, max_digits=20, decimal_places=8)
    currency: str = Field(pattern=r"^[A-Za-z]{3,10}$")

    @field_validator("amount", mode="before")
    @classmethod
    def text_only(cls, value):
        if isinstance(value, float):
            raise ValueError('Send the amount as text, for example "49.99".')
        return value


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def create_project(db: Session, box: Fernet, name: str, stripe: str | None = None, nowpayments: str | None = None) -> tuple[Project, str]:
    key = "kg_" + secrets.token_urlsafe(32)
    seal = lambda s: box.encrypt(s.encode()).decode() if s else None  # noqa: E731
    project = Project(id=secrets.token_hex(8), name=name, key_hash=hash_key(key), stripe_secret=seal(stripe), nowpayments_secret=seal(nowpayments))
    db.add(project)
    db.flush()
    return project, key


def load_box() -> Fernet:
    key = (os.environ.get("KUDIGUARD_KEY") or "").strip()
    if not key:
        raise NotConfigured("KUDIGUARD_KEY is missing. Make one as shown in the README and add it to the settings.")
    try:
        return Fernet(key)
    except ValueError as error:
        raise NotConfigured("KUDIGUARD_KEY is not a valid key. Make a new one as shown in the README.") from error


class Setup:
    """Connects on the first request, so the app can start and explain what is missing."""

    def __init__(self, sessions=None, box=None):
        self._sessions, self._box, self._lock = sessions, box, threading.Lock()

    @property
    def box(self) -> Fernet:
        if self._box is None:
            self._box = load_box()
        return self._box

    @property
    def sessions(self) -> sessionmaker:
        if self._sessions is None:
            with self._lock:
                if self._sessions is None:
                    self.box  # check the key first: without it nothing can work
                    self._sessions = connect()
        return self._sessions


def create_app(sessions: sessionmaker | None = None, box: Fernet | None = None) -> FastAPI:
    app = FastAPI(title="Kudiguard", version="0.1.0", description="Checks every payment before you deliver.")
    setup = Setup(sessions, box)

    @app.exception_handler(NotConfigured)
    def not_configured(_: Request, error: NotConfigured):
        return JSONResponse({"detail": str(error)}, 503)

    @app.exception_handler(OperationalError)
    def database_down(_: Request, error: OperationalError):
        # Providers retry on an error, so no payment message is lost.
        log.error("Database error: %s", type(error.orig).__name__)
        return JSONResponse({"detail": "The database did not answer. Check DATABASE_URL and try again."}, 503)

    def session():
        with setup.sessions.begin() as db:
            yield db

    Db = Annotated[Session, Depends(session, scope="function")]

    def project(db: Db, authorization: Annotated[str, Header()] = "") -> Project:
        scheme, _, key = authorization.partition(" ")
        found = db.scalars(select(Project).where(Project.key_hash == hash_key(key))).first() if scheme.lower() == "bearer" and key else None
        if not found:
            raise HTTPException(401, "Missing or wrong API key.")
        return found

    Mine = Annotated[Project, Depends(project, scope="function")]

    @app.middleware("http")
    async def headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Cache-Control"] = "no-store"
        if not request.url.path.startswith("/docs"):
            response.headers["Content-Security-Policy"] = "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'"
        return response

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    def show(order: Order) -> dict:
        state = guard.state_of(order)
        return {"reference": order.reference, "amount": order.amount, "currency": order.currency.upper(), "state": state, "deliver": state in guard.DELIVER}

    @app.get("/health")
    def health(db: Db):
        """Checks the settings and the database."""
        db.execute(select(1))
        return {"ok": True}

    @app.get("/", include_in_schema=False)
    def dashboard():
        return FileResponse(STATIC / "index.html")

    @app.post("/v1/orders", status_code=201)
    def add_order(body: NewOrder, db: Db, me: Mine):
        """Tell Kudiguard what you expect to be paid. Safe to repeat."""
        amount, currency = format(body.amount, "f"), body.currency.lower()
        order, created = guard.expect(db, me.id, body.reference, amount, currency)
        if not created and (Decimal(order.amount) != body.amount or order.currency != currency):
            raise HTTPException(409, "This order exists with a different amount or currency.")
        return JSONResponse(show(order), 201 if created else 200)

    @app.get("/v1/orders")
    def list_orders(db: Db, me: Mine, limit: int = 100):
        rows = db.scalars(select(Order).where(Order.project_id == me.id).order_by(Order.id.desc()).limit(max(1, min(limit, 500))))
        return [show(o) for o in rows]

    @app.get("/v1/orders/{reference:path}")
    def get_order(reference: str, db: Db, me: Mine):
        """Ask before you deliver. Only release goods when `deliver` is true."""
        order = guard.find(db, me.id, reference)
        if not order:
            raise HTTPException(404, "No order with that reference.")
        lines = db.scalars(select(Entry).where(Entry.project_id == me.id, Entry.reference == reference).order_by(Entry.number))
        return show(order) | {"history": [{"number": e.number, "at": e.at, "kind": e.kind, "detail": e.detail, "hash": e.hash} for e in lines]}

    @app.get("/v1/problems")
    def problems(db: Db, me: Mine):
        """Payments with no order, double payments, and counts of rejected messages."""
        lines = db.scalars(select(Entry).where(Entry.project_id == me.id, Entry.kind.in_(["unknown_order", "paid_twice"])).order_by(Entry.number.desc()).limit(100))
        rejected = db.scalars(select(Rejection).where(Rejection.project_id == me.id))
        return {"payments": [{"at": e.at, "reference": e.reference, "kind": e.kind, "detail": e.detail} for e in lines],
                "rejected": [{"provider": r.provider, "reason": r.reason, "count": r.count} for r in rejected]}

    @app.get("/v1/history/check")
    def check(db: Db, me: Mine):
        """Prove that nobody edited the history. Keep `latest_hash` elsewhere to also catch deleted endings."""
        return guard.check_history(db, me.id)

    @app.post("/hooks/{project_id}/{provider}")
    async def hook(project_id: str, provider: str, request: Request):
        """Point Stripe or NOWPayments here."""
        if provider not in PROVIDERS or not re.fullmatch(r"[0-9a-f]{16}", project_id):
            raise HTTPException(404, "Unknown address.")
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY:
                raise HTTPException(413, "Message too large.")
        return await run_in_threadpool(handle, project_id, provider, body, request.headers)

    def handle(project_id: str, provider: str, body: bytes, headers):
        with setup.sessions.begin() as db:
            found = db.get(Project, project_id)
            sealed = getattr(found, f"{provider}_secret", None) if found else None
            if not sealed:
                raise HTTPException(404, "Unknown address.")
            try:
                payment = PROVIDERS[provider](body, headers, setup.box.decrypt(sealed.encode()).decode())
            except Rejected as error:
                guard.lock(db, project_id)
                row = db.get(Rejection, (project_id, provider, str(error)))
                if row:
                    row.count, row.last_at = row.count + 1, now()
                else:
                    db.add(Rejection(project_id=project_id, provider=provider, reason=str(error), count=1, last_at=now()))
                return JSONResponse({"verdict": "rejected", "reason": str(error)}, 400)
            verdict, reason = guard.receive(db, project_id, payment)
            return {"verdict": verdict, "reason": reason}

    return app


app = create_app()
