# Kudiguard

Checks every payment before you deliver.

Shops that take cards and crypto trust a message that says "paid". That message can be fake, late, repeated, or for the wrong amount. Kudiguard sits between the payment provider and the shop and answers one question: **is it safe to deliver?**

Works with Stripe Checkout and NOWPayments. Built with Python, FastAPI and SQLAlchemy.

## What it catches

| Problem | What happens |
| --- | --- |
| Forged or unsigned message | Rejected and counted |
| Old Stripe message sent again | Rejected after five minutes |
| Same message twice | Counted once |
| Too little, or the wrong currency | Order is held |
| Two payments for one order | Second one flagged for refund |
| Payment with no order | Flagged, then matched if the order arrives |
| No payment after an hour | Shown as missing |
| Someone edits the payment history | The hash chain breaks and shows where |

## Run it

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
export KUDIGUARD_KEY=$(python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())")
python -m app.cli "My shop" --stripe --nowpayments
uvicorn app.main:app --reload
```

Keep the same `KUDIGUARD_KEY` between runs. Open http://localhost:8000 for the dashboard and http://localhost:8000/docs for the API.

## Put it on Vercel

Vercel does not keep files, so it needs a PostgreSQL database. A free Supabase project works.

1. In Supabase, click **Connect** and copy the **Transaction pooler** address (port 6543). Put your database password in it.
2. In Vercel, open **Settings, Environment Variables** and add `DATABASE_URL` and `KUDIGUARD_KEY`. Then redeploy.
3. Open `/health`. It should say `{"ok":true}`. If not, it says what is missing.
4. Add a shop from your own computer, with the same two values exported: `python -m app.cli "My shop" --stripe`

Tables live in their own `kudiguard` schema. Supabase does not publish it over its public API unless you turn that on. Leave it off.

## Use it

```bash
# 1. Say what you expect. Amounts are text, never floats.
curl -X POST localhost:8000/v1/orders -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" -d '{"reference":"A1001","amount":"49.99","currency":"USD"}'

# 2. Point the provider's webhook at the address the setup command printed.
#    Stripe: pass the order as client_reference_id. Add metadata.order_id to the payment too.
#    NOWPayments: pass it as order_id.

# 3. Ask before you deliver.
curl localhost:8000/v1/orders/A1001 -H "Authorization: Bearer $KEY"
# {"state":"paid","deliver":true, ...}
```

## Test it

```bash
python -m pytest -q
```

## Limits today

- It has not been used with real money or had an outside security review.
- Several small payments for one order are not added together.
- It reads the provider's messages. It does not look at the blockchain itself yet.
- The hash chain catches edits and removed lines. To catch deleted endings, keep `latest_hash` from `/v1/history/check` somewhere else.
- Put it behind HTTPS and a rate limiter. It includes neither.
