"""Run real scenarios through the engine and save the answers for the public demo page."""
import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))
from sqlalchemy import update  # noqa: E402

from app.db import Entry  # noqa: E402
from tests.helpers import Shop  # noqa: E402


def run(title, story, act, check=False):
    with tempfile.TemporaryDirectory() as folder:
        shop = Shop(f"sqlite:///{folder}/demo.db")
        shop.expect("A1001")
        answer = act(shop).json()
        order = shop.order("A1001")
        result = {"title": title, "story": story, "verdict": answer["verdict"], "reason": answer["reason"], "deliver": order["deliver"],
                  "history": [{"kind": h["kind"], "detail": h["detail"], "hash": h["hash"][:12]} for h in order["history"]]}
        if check:
            result["check"] = shop.http.get("/v1/history/check", headers=shop.auth).json()
        shop.sessions.kw["bind"].dispose()
        return result


def twice(shop):
    shop.stripe("A1001")
    return shop.stripe("A1001")


def both(shop):
    shop.stripe("A1001")
    return shop.now("A1001")


def tamper(shop):
    answer = shop.stripe("A1001", cents=100)
    with shop.sessions.begin() as db:
        db.execute(update(Entry).where(Entry.number == 2).values(kind="paid", detail="stripe: The full amount arrived. Safe to deliver."))
    return answer


SCENES = [
    run("Pay in full", "A customer pays 49.99 USD by card. Stripe signs the message.", lambda s: s.stripe("A1001")),
    run("Fake a payment", "Someone sends “order A1001 is paid” without the secret key.", lambda s: s.stripe("A1001", secret="guess")),
    run("Change the price", "The message is genuine, but the customer paid 1.00 USD for a 49.99 USD order.", lambda s: s.stripe("A1001", cents=100)),
    run("Send too little Bitcoin", "The order needs 0.0005 BTC. Only 0.0003 BTC arrives.", lambda s: s.now("A1001", received="0.0003", status="partially_paid")),
    run("Send the message twice", "The same Stripe message arrives again.", twice),
    run("Pay twice", "The customer pays by card, then pays again with Bitcoin.", both),
    run("Reuse an old message", "A real message from 15 minutes ago is captured and sent again.", lambda s: s.stripe("A1001", at=time.time() - 900)),
    run("Edit the records", "After a 1.00 USD payment, someone with database access rewrites the history to say it was paid in full.", tamper, check=True),
]
Path(sys.argv[1]).write_text(json.dumps(SCENES, ensure_ascii=False, indent=1))
print(*(f"{s['title']}: {s['verdict']} / {s['reason']} / deliver={s['deliver']} / {s.get('check', '')}" for s in SCENES), sep="\n")
