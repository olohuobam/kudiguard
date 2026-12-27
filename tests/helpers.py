import hashlib
import hmac
import json
import os
import time

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from app.db import Base, connect
from app.main import create_app, create_project
from app.providers import _Number, sorted_json

STRIPE, NOW = "whsec_test", "ipn_test"


class Shop:
    def __init__(self, url):
        url = os.environ.get("TEST_DATABASE_URL", url)
        self.sessions, box = connect(url), Fernet(Fernet.generate_key())
        if url.startswith("postgresql"):
            with self.sessions.begin() as db:
                for table in reversed(Base.metadata.sorted_tables):
                    db.execute(table.delete())
        with self.sessions.begin() as db:
            project, self.key = create_project(db, box, "Test shop", STRIPE, NOW)
            self.id = project.id
        self.http = TestClient(create_app(self.sessions, box))
        self.auth = {"Authorization": f"Bearer {self.key}"}

    def expect(self, ref, amount="49.99", currency="USD"):
        return self.http.post("/v1/orders", json={"reference": ref, "amount": amount, "currency": currency}, headers=self.auth)

    def order(self, ref):
        return self.http.get(f"/v1/orders/{ref}", headers=self.auth).json()

    def stripe(self, ref, cents=4999, event="evt_1", intent="pi_1", currency="usd", kind="checkout.session.completed", secret=STRIPE, at=None, **extra):
        item = {"id": "cs_1", "client_reference_id": ref, "amount_total": cents, "currency": currency, "payment_status": "paid", "payment_intent": intent} | extra
        body = json.dumps({"id": event, "type": kind, "data": {"object": item}}).encode()
        t = str(int(at or time.time()))
        sig = hmac.new(secret.encode(), t.encode() + b"." + body, hashlib.sha256).hexdigest()
        return self.http.post(f"/hooks/{self.id}/stripe", content=body, headers={"Stripe-Signature": f"t={t},v1={sig},destination=we_1"})

    def now(self, ref, asked="0.0005", received="0.0005", price="49.99", status="finished", pid=77, secret=NOW):
        # Written by hand so the numbers keep their exact text, as they do on the wire.
        body = f'{{"payment_status":"{status}","payment_id":{pid},"order_id":"{ref}","price_amount":{price},"price_currency":"usd","pay_amount":{asked},"actually_paid":{received},"pay_currency":"btc","fee":{{"currency":"btc","depositFee":0.000001}}}}'
        data = json.loads(body, parse_float=_Number, parse_int=_Number)
        sig = hmac.new(secret.encode(), sorted_json(data).encode(), hashlib.sha512).hexdigest()
        return self.http.post(f"/hooks/{self.id}/nowpayments", content=body, headers={"x-nowpayments-sig": sig})
