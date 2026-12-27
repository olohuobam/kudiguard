import json
import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from sqlalchemy import delete, select, update

from app.db import Entry, Order, now
from app.providers import sorted_json

from .helpers import Shop


@pytest.fixture
def shop(tmp_path):
    return Shop(f"sqlite:///{tmp_path}/t.db")


def verdict(response):
    return response.json()["verdict"]


def test_full_payment_can_be_delivered(shop):
    assert shop.expect("A1").status_code == 201
    assert shop.order("A1")["deliver"] is False
    assert verdict(shop.stripe("A1")) == "paid"
    assert shop.order("A1")["deliver"] is True


def test_crypto_payment(shop):
    shop.expect("A1")
    assert verdict(shop.now("A1", status="confirming")) == "pending"
    assert shop.order("A1")["deliver"] is False
    assert verdict(shop.now("A1")) == "paid"


@pytest.mark.parametrize("send", ["stripe", "now"])
def test_forged_message_is_rejected(shop, send):
    shop.expect("A1")
    r = getattr(shop, send)("A1", secret="guess")
    assert r.status_code == 400 and r.json()["reason"] == "bad_signature"
    assert shop.order("A1")["state"] == "waiting"
    assert shop.http.get("/v1/problems", headers=shop.auth).json()["rejected"][0]["count"] == 1


def test_unsigned_and_junk_messages(shop):
    for provider in ("stripe", "nowpayments"):
        assert shop.http.post(f"/hooks/{shop.id}/{provider}", content=b"{}").status_code == 400
    assert shop.http.post(f"/hooks/{shop.id}/nowpayments", content=b"[1", headers={"x-nowpayments-sig": "x"}).status_code == 400
    assert shop.http.post(f"/hooks/{shop.id}/stripe", content=b"x" * 70000).status_code == 413
    assert shop.http.post(f"/hooks/{'0' * 16}/stripe", content=b"{}").status_code == 404


def test_old_stripe_message_is_rejected(shop):
    shop.expect("A1")
    assert shop.stripe("A1", at=now().timestamp() - 900).json()["reason"] == "too_old"


def test_same_message_twice_counts_once(shop):
    shop.expect("A1")
    shop.stripe("A1")
    assert verdict(shop.stripe("A1")) == "already_seen"
    assert len(shop.order("A1")["history"]) == 2


def test_two_payments_for_one_order(shop):
    shop.expect("A1")
    shop.stripe("A1")
    assert verdict(shop.now("A1")) == "paid_twice"
    assert shop.order("A1")["state"] == "paid"
    assert shop.http.get("/v1/problems", headers=shop.auth).json()["payments"][0]["kind"] == "paid_twice"


def test_two_messages_about_one_payment(shop):
    shop.expect("A1")
    shop.stripe("A1", event="evt_1")
    assert verdict(shop.stripe("A1", event="evt_2")) == "repeat"


def test_short_payments_are_held(shop):
    shop.expect("A1"), shop.expect("A2"), shop.expect("A3")
    assert verdict(shop.stripe("A1", cents=100)) == "underpaid"
    assert verdict(shop.now("A2", received="0.0003", status="partially_paid", pid=1)) == "underpaid"
    # The customer changed the price before paying.
    assert verdict(shop.now("A3", price="1", pid=2)) == "underpaid"
    assert not any(shop.order(r)["deliver"] for r in ("A1", "A2", "A3"))


def test_finished_but_short_is_still_held(shop):
    shop.expect("A1")
    assert verdict(shop.now("A1", received="0.0004", status="finished")) == "underpaid"


def test_tiny_network_rounding_is_accepted(shop):
    shop.expect("A1")
    assert verdict(shop.now("A1", received="0.000499")) == "paid"


def test_overpayment_delivers_and_explains(shop):
    shop.expect("A1")
    assert verdict(shop.now("A1", received="0.0006")) == "overpaid"
    assert shop.order("A1")["deliver"] is True


def test_wrong_currency(shop):
    shop.expect("A1", "5000", "NGN")
    assert verdict(shop.stripe("A1", cents=500000, currency="usd")) == "wrong_currency"


def test_currencies_without_two_decimals(shop):
    shop.expect("JP", "500", "JPY"), shop.expect("KW", "12.500", "KWD")
    assert verdict(shop.stripe("JP", cents=500, currency="jpy", event="e1")) == "paid"
    assert verdict(shop.stripe("KW", cents=12500, currency="kwd", event="e2", intent="pi_2")) == "paid"


def test_late_failure_does_not_undo_a_paid_order(shop):
    shop.expect("A1")
    shop.now("A1")
    assert verdict(shop.now("A1", status="expired", pid=78)) == "failed"
    assert shop.order("A1")["state"] == "paid"


def test_refund_stops_delivery(shop):
    shop.expect("A1")
    shop.stripe("A1")
    r = shop.stripe("A1", event="evt_2", kind="charge.refunded", amount_refunded=4999)
    assert verdict(r) == "refunded" and shop.order("A1")["deliver"] is False


def test_refund_without_a_reference_finds_its_order(shop):
    shop.expect("A1")
    shop.stripe("A1")
    assert verdict(shop.stripe(None, event="evt_2", kind="charge.refunded", amount_refunded=4999)) == "refunded"
    assert shop.order("A1")["state"] == "refunded"


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_signature_made_by_javascript_is_accepted(shop):
    shop.expect("A1")
    script = """
const c=require('crypto');const sort=o=>Object.keys(o).sort().reduce((r,k)=>{r[k]=o[k]&&typeof o[k]==='object'&&!Array.isArray(o[k])?sort(o[k]):o[k];return r},{});
const m={payment_id:5077125051,payment_status:'finished',price_amount:49.99,price_currency:'usd',pay_amount:155.38559757,actually_paid:155.38559757,pay_currency:'trx',order_id:'A1',order_description:'Café / 1"x"',fee:{withdrawalFee:1e-7,depositFee:0,currency:'trx'},invoice_id:null};
const b=JSON.stringify(m);console.log(JSON.stringify([b,c.createHmac('sha512','ipn_test').update(JSON.stringify(sort(m))).digest('hex')]))"""
    body, sig = json.loads(subprocess.run(["node", "-e", script], capture_output=True, check=True, text=True).stdout)
    r = shop.http.post(f"/hooks/{shop.id}/nowpayments", content=body.encode(), headers={"x-nowpayments-sig": sig})
    assert verdict(r) == "paid"


def test_payment_before_order(shop):
    assert verdict(shop.stripe("A1")) == "unknown_order"
    assert shop.expect("A1").json()["deliver"] is True


def test_missing_payment_shows_after_an_hour(shop):
    shop.expect("A1")
    with shop.sessions.begin() as db:
        db.execute(update(Order).values(created_at=now() - timedelta(hours=2)))
    assert shop.order("A1")["state"] == "missing"


def test_order_registration_is_repeatable(shop):
    assert shop.expect("A1").status_code == 201
    assert shop.expect("A1").status_code == 200
    assert shop.expect("A1", "1.00").status_code == 409
    r = shop.http.post("/v1/orders", content='{"reference":"F","amount":1.1,"currency":"USD"}', headers=shop.auth)
    assert r.status_code == 422


def test_shops_cannot_see_each_other(shop, tmp_path):
    from cryptography.fernet import Fernet
    from app.main import create_project
    shop.expect("A1")
    with shop.sessions.begin() as db:
        _, other = create_project(db, Fernet(Fernet.generate_key()), "Other")
    assert shop.http.get("/v1/orders/A1", headers={"Authorization": f"Bearer {other}"}).status_code == 404
    assert shop.http.get("/v1/orders").status_code == 401
    assert shop.http.get("/v1/orders", headers={"Authorization": "Bearer nope"}).status_code == 401


@pytest.mark.skipif("TEST_DATABASE_URL" in os.environ, reason="reads the SQLite file")
def test_secrets_and_keys_are_not_stored_in_the_clear(shop, tmp_path):
    raw = (tmp_path / "t.db").read_bytes()
    assert b"whsec_test" not in raw and b"ipn_test" not in raw and shop.key.encode() not in raw


def test_edited_history_is_caught(shop):
    shop.expect("A1"), shop.stripe("A1")
    check = lambda: shop.http.get("/v1/history/check", headers=shop.auth).json()  # noqa: E731
    assert check()["intact"] is True
    with shop.sessions.begin() as db:
        first = db.scalars(select(Entry).order_by(Entry.number)).first()
        db.execute(update(Entry).where(Entry.id == first.id).values(detail="Waiting for 1.00 USD."))
    assert check() == {"intact": False, "broken_at": 1}


def test_removed_line_is_caught(shop):
    shop.expect("A1"), shop.stripe("A1")
    with shop.sessions.begin() as db:
        db.execute(delete(Entry).where(Entry.number == 1))
    assert shop.http.get("/v1/history/check", headers=shop.auth).json()["intact"] is False


def test_many_payments_at_once_settle_one(shop):
    shop.expect("A1")
    with ThreadPoolExecutor(8) as pool:
        got = [verdict(r) for r in pool.map(lambda i: shop.stripe("A1", event=f"e{i}", intent=f"p{i}"), range(24))]
    assert got.count("paid") == 1 and got.count("paid_twice") == 23
    assert shop.http.get("/v1/history/check", headers=shop.auth).json() ["lines"] == 25


def test_sorted_json_matches_javascript():
    assert sorted_json({"b": [1, {"d": None, "c": True}], "a": "naïve/é"}) == '{"a":"naïve/é","b":[1,{"c":true,"d":null}]}'
    assert json.loads(sorted_json({"x": "\n"})) == {"x": "\n"}


def test_missing_settings_are_explained(monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import create_app
    for name in ("KUDIGUARD_KEY", "DATABASE_URL", "POSTGRES_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("VERCEL", "1")
    http = TestClient(create_app())
    assert http.get("/").status_code == 200
    assert http.get("/health").status_code == 503 and "KUDIGUARD_KEY" in http.get("/health").json()["detail"]
    monkeypatch.setenv("KUDIGUARD_KEY", "nonsense")
    assert "not a valid key" in http.get("/health").json()["detail"]
    from cryptography.fernet import Fernet
    monkeypatch.setenv("KUDIGUARD_KEY", Fernet.generate_key().decode())
    assert "DATABASE_URL is missing" in http.get("/health").json()["detail"]
    monkeypatch.setenv("DATABASE_URL", "sqlite:///x.db")
    assert "must be a PostgreSQL" in http.get("/health").json()["detail"]
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:hunter2@127.0.0.1:1/x")
    r = http.get("/health")
    assert r.status_code == 503 and "did not answer" in r.json()["detail"] and "hunter2" not in r.text


def test_hosted_addresses_are_understood(monkeypatch):
    from app.db import database_url
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("POSTGRES_URL", "postgres://postgres.abc:p%40ss@h.pooler.supabase.com:6543/postgres?sslmode=require&supa=base-pooler.x")
    url = database_url()
    assert url.drivername == "postgresql+psycopg" and url.password == "p@ss" and dict(url.query) == {"sslmode": "require"}
