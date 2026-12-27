"""Database models. SQLite for development, PostgreSQL in production."""
import os
from datetime import datetime, timezone

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, create_engine, event, make_url, text
from sqlalchemy.engine import URL
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker
from sqlalchemy.pool import NullPool


def now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Project(Base):
    """One merchant or shop."""
    __tablename__ = "projects"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    stripe_secret: Mapped[str | None] = mapped_column(Text)  # encrypted
    nowpayments_secret: Mapped[str | None] = mapped_column(Text)  # encrypted


class Order(Base):
    """What the shop expects to be paid."""
    __tablename__ = "orders"
    __table_args__ = (UniqueConstraint("project_id", "reference"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    reference: Mapped[str] = mapped_column(String(120))
    amount: Mapped[str] = mapped_column(String(40))  # decimal text, never a float
    currency: Mapped[str] = mapped_column(String(10))
    state: Mapped[str] = mapped_column(String(24), default="waiting")
    paid_by: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Message(Base):
    """A verified message from a payment provider, stored once."""
    __tablename__ = "messages"
    __table_args__ = (UniqueConstraint("project_id", "provider", "message_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    provider: Mapped[str] = mapped_column(String(20))
    message_id: Mapped[str] = mapped_column(String(200))
    reference: Mapped[str | None] = mapped_column(String(120), index=True)
    payment: Mapped[str] = mapped_column(Text)  # normalised JSON
    verdict: Mapped[str] = mapped_column(String(24))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Entry(Base):
    """One line of the history. Each line carries the hash of the line before it."""
    __tablename__ = "entries"
    __table_args__ = (UniqueConstraint("project_id", "number"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"))
    number: Mapped[int] = mapped_column(Integer)
    reference: Mapped[str | None] = mapped_column(String(120), index=True)
    at: Mapped[str] = mapped_column(String(40))
    kind: Mapped[str] = mapped_column(String(40))
    detail: Mapped[str] = mapped_column(Text)
    previous: Mapped[str] = mapped_column(String(64))
    hash: Mapped[str] = mapped_column(String(64))


class Rejection(Base):
    """Counts of rejected messages. Counted, not stored, so an attacker cannot fill the disk."""
    __tablename__ = "rejections"
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id"), primary_key=True)
    provider: Mapped[str] = mapped_column(String(20), primary_key=True)
    reason: Mapped[str] = mapped_column(String(40), primary_key=True)
    count: Mapped[int] = mapped_column(Integer, default=0)
    last_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


SCHEMA = "kudiguard"  # Supabase publishes the "public" schema over its API, so stay out of it.


class NotConfigured(Exception):
    """A setting is missing. The message says which one."""


def database_url() -> URL:
    """Read the address in any form that Supabase, Vercel or Neon hands out."""
    # An empty value means the same as a missing one.
    raw = (os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL") or "").strip()
    hosted = bool(os.environ.get("VERCEL"))
    if not raw:
        if hosted:
            raise NotConfigured("DATABASE_URL is missing. Add a PostgreSQL address in the project settings, then redeploy.")
        raw = "sqlite:///kudiguard.db"
    try:
        url = make_url(raw)
    except Exception as error:
        raise NotConfigured("DATABASE_URL is not a database address.") from error
    if url.drivername in ("postgres", "postgresql"):
        url = url.set(drivername="postgresql+psycopg")
    elif hosted:
        raise NotConfigured("DATABASE_URL must be a PostgreSQL address here.")
    if url.drivername.startswith("postgresql"):
        # Drop hosting extras that PostgreSQL itself does not understand.
        url = url.difference_update_query(["supa", "pgbouncer", "connection_limit"])
        if hosted and "sslmode" not in url.query:
            url = url.update_query_dict({"sslmode": "require"})
    return url


def connect(url: str | URL | None = None) -> sessionmaker:
    url = make_url(url) if url else database_url()
    if url.drivername.startswith("postgresql"):
        # No local pool and no prepared statements: both clash with serverless and with poolers.
        engine = create_engine(url, poolclass=NullPool, connect_args={"prepare_threshold": None, "connect_timeout": 10},
                               execution_options={"schema_translate_map": {None: SCHEMA}})
        with engine.begin() as conn:
            conn.execute(text("SELECT pg_advisory_xact_lock(730542)"))  # one instance sets up at a time
            conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}"))
            Base.metadata.create_all(conn)
        return sessionmaker(engine, expire_on_commit=False)

    engine = create_engine(url, connect_args={"check_same_thread": False, "timeout": 15})
    if url.drivername.startswith("sqlite"):
        # Take the write lock at the start, so two messages cannot judge one order at once.
        @event.listens_for(engine, "connect")
        def _manual(conn, _):
            conn.isolation_level = None

        @event.listens_for(engine, "begin")
        def _begin(conn):
            conn.exec_driver_sql("BEGIN IMMEDIATE")
    Base.metadata.create_all(engine)
    return sessionmaker(engine, expire_on_commit=False)
