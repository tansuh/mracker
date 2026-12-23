# mracker

[![CI](https://github.com/tansuh/mracker/actions/workflows/ci.yml/badge.svg)](https://github.com/tansuh/mracker/actions/workflows/ci.yml)

A double-entry financial ledger and payment processing API built with FastAPI and PostgreSQL.

Every money movement is recorded as a transaction made of two or more ledger entries that must sum to zero per currency. Balances are never stored; they are derived from the ledger on every read, so a balance can't drift away from the entries behind it.

![Terminal demo: posting a payment, safely retrying it with the same idempotency key, checking the balance, rejecting an unbalanced transaction, and receiving a signed webhook](docs/demo.gif)

**Contents:** [Quickstart](#quickstart) · [How it works](#how-it-works) · [API](#api) · [Webhooks](#webhooks) · [Reconciliation](#reconciliation) · [Development](#development) · [Limitations](#limitations) · [License](#license)

## Features

- **Double-entry ledger.** Transactions are validated before anything is written: at least two entries, entries balance to zero per currency, every account exists, and each entry's currency matches its account.
- **Integer amounts.** Amounts are stored as `BIGINT` in minor units (for example pence or cents), so there is no floating-point rounding.
- **Idempotent writes.** `POST /transactions` requires an `Idempotency-Key` header. Retrying with the same key and body returns the original transaction. Reusing a key with a different body is rejected. Concurrent requests with the same key create exactly one transaction.
- **Signed webhooks.** Each posted transaction enqueues a `transaction.posted` event in the same database transaction (an outbox pattern). A background worker delivers it with an HMAC-SHA256 signature and retries with exponential backoff.
- **Reconciliation.** A job heals or cleans up stuck idempotency keys and reports webhook events that are stale or have failed.
- **Admin views.** Read-only HTML pages list recent accounts (with balances) and transactions.

Built with Python 3.12, FastAPI, SQLAlchemy, Pydantic v2 and PostgreSQL 16.

## Quickstart

You need Docker with Compose.

**1. Start the stack.** The worker sends events to `WEBHOOK_ENDPOINT_URL`, so point it at a server you control. The API works without these two variables, but the worker will exit.

```bash
export WEBHOOK_ENDPOINT_URL=https://your-server.example/webhooks
export WEBHOOK_SECRET=change-me
docker compose up --build -d
```

**2. Create two accounts.** There is no endpoint for this yet, so insert them directly:

```bash
docker compose exec -T postgres psql -U ledger -d mracker <<'SQL'
INSERT INTO accounts (id, name, type, currency) VALUES
  ('11111111-1111-1111-1111-111111111111', 'Alice', 'customer_balance', 'GBP'),
  ('22222222-2222-2222-2222-222222222222', 'Platform cash', 'platform_cash', 'GBP');
SQL
```

**3. Move £25.00 from one to the other:**

```bash
curl -X POST http://localhost:8000/transactions \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: payment-001" \
  -d '{
    "tx_type": "payment",
    "entries": [
      {"account_id": "11111111-1111-1111-1111-111111111111", "amount": -2500, "currency": "GBP"},
      {"account_id": "22222222-2222-2222-2222-222222222222", "amount":  2500, "currency": "GBP"}
    ],
    "metadata": {"reference": "invoice-42"}
  }'
```

Run the same command again and you get the same transaction back; the money moves once.

**4. Check the balance:**

```bash
curl http://localhost:8000/accounts/22222222-2222-2222-2222-222222222222/balance
# {"account_id":"22222222-2222-2222-2222-222222222222","balance":2500}
```

Interactive API docs are at http://localhost:8000/docs, and the admin pages start at http://localhost:8000/admin/accounts.

## How it works

```mermaid
flowchart LR
    client[Client] -->|POST /transactions| api[API]
    api -->|1. claim idempotency key| db[(PostgreSQL)]
    api -->|2. transaction + entries + webhook event, one commit| db
    worker[Worker] -->|poll every 2s| db
    worker -->|signed POST| endpoint[Your webhook endpoint]
    recon[Reconciliation job] -->|repair stuck keys, report bad events| db
```

The webhook event is committed together with the transaction, so a posted transaction always has an event and a rejected one never does.

```
app/
├── main.py              # FastAPI app and public endpoints
├── admin.py             # /admin HTML views
├── worker.py            # Webhook delivery worker
├── database.py          # Engine, session, DATABASE_URL
├── models.py            # SQLAlchemy models
├── schemas.py           # Pydantic request/response schemas
└── services/
    ├── ledger.py          # Transaction validation, posting, balances
    ├── idempotency.py     # Idempotency-key claim/wait logic
    ├── webhooks.py        # Event enqueueing, signing, delivery
    └── reconciliation.py  # Cleanup and reporting job
tests/                   # Ledger, webhook and concurrency tests
schema.sql               # Reference only; tables are created from models.py
```

## API

### `POST /transactions`

Posts a balanced transaction. See the [quickstart](#quickstart) for a full request.

| Field        | Required | Description                                                        |
|--------------|----------|--------------------------------------------------------------------|
| `Idempotency-Key` (header) | yes | Unique per logical payment; reuse it when retrying        |
| `tx_type`    | yes      | Free-form label, such as `payment`                                 |
| `entries`    | yes      | Two or more of `account_id`, `amount` (non-zero integer, minor units) and `currency` (3 letters) |
| `metadata`   | no       | Any JSON object, stored with the transaction                       |

Response `201 Created`:

```json
{
  "id": "…",
  "status": "posted",
  "entries": [
    {"account_id": "…", "amount": -2500, "currency": "GBP"},
    {"account_id": "…", "amount": 2500, "currency": "GBP"}
  ]
}
```

| Status | Meaning                                                                    |
|--------|----------------------------------------------------------------------------|
| `201`  | Transaction posted, or the original result returned for a repeated key    |
| `404`  | One or more accounts don't exist                                           |
| `409`  | Key was reused with a different body, or the same key is still in progress |
| `422`  | Unbalanced entries, fewer than two entries, currency mismatch, zero amount, or invalid currency code |

### `GET /accounts/{account_id}/balance`

```json
{"account_id": "…", "balance": 2500}
```

The balance is the sum of all ledger entries for the account, in minor units. An unknown account ID returns a balance of `0`, not a `404`.

### Admin

- `GET /admin/accounts` lists the 100 most recent accounts with their balances.
- `GET /admin/transactions` lists the 100 most recent transactions with their entries.

> [!WARNING]
> Neither the API nor the admin pages have authentication. Don't expose them publicly.

## Webhooks

Each posted transaction produces a `transaction.posted` event:

```json
{
  "event_type": "transaction.posted",
  "transaction": {
    "id": "…",
    "status": "posted",
    "type": "transfer",
    "entries": [{"account_id": "…", "amount": -2500, "currency": "GBP"}, …]
  }
}
```

Requests are sent with a `Mracker-Signature` header in the form `t=<unix_timestamp>,v1=<hex_signature>`. The signature is `HMAC-SHA256(secret, "<timestamp>.<raw_body>")`.

To verify a delivery on the receiving end, use `verify_signature` from `app/services/webhooks.py`. It compares in constant time and rejects timestamps more than 5 minutes off to prevent replays.

Any non-2xx response or network error is retried after 30s, 1m, 5m, 30m and 2h. After 6 failed attempts the event is marked `failed`.

The same event can arrive more than once, for example if the worker stops before recording a success. Make your handler idempotent by keying on `transaction.id`.

## Reconciliation

Nothing schedules this job; run it by hand or from cron.

```bash
docker compose exec api python -m app.services.reconciliation
```

- **Idempotency keys** stuck in `processing` for over 5 minutes are marked `completed` if a matching transaction exists, and deleted otherwise so the client can retry.
- **Webhook events** that have been `pending` for over 30 minutes past their scheduled attempt, or that are `failed`, are reported for follow-up.

## Development

### Run without Docker for the app

Create a `.env` file in the project root. It is gitignored, and both the API and the worker load it:

```bash
DATABASE_URL=postgresql://ledger:ledger@localhost:5432/mracker
WEBHOOK_ENDPOINT_URL=https://your-server.example/webhooks
WEBHOOK_SECRET=change-me
```

Then install, create the tables and start the API:

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
docker compose up -d postgres
python -c "from app.database import Base, engine; from app import models; Base.metadata.create_all(engine)"
uvicorn app.main:app --reload
```

Start the worker in a second terminal, with the virtual environment activated:

```bash
python -m app.worker
```

### Configuration

| Variable               | Used by                     | Default                                                  |
|------------------------|-----------------------------|----------------------------------------------------------|
| `DATABASE_URL`         | API, worker, reconciliation | `postgresql://ledger:ledger@localhost:5432/ledger`       |
| `WEBHOOK_ENDPOINT_URL` | worker                      | none (required)                                          |
| `WEBHOOK_SECRET`       | worker                      | none (required)                                          |
| `TEST_DATABASE_URL`    | tests                       | `postgresql://ledger:ledger@localhost:5432/mracker_test` |

Compose creates a database called `mracker`, not the default `ledger`, so set `DATABASE_URL` when running outside Docker. Inside Compose it is already set.

### Tests

The tests run against a real PostgreSQL database and drop their tables afterwards, so give them a database of their own:

```bash
docker compose up -d postgres
docker compose exec postgres createdb -U ledger mracker_test   # first time only
pytest tests/ -v
```

They cover ledger validation, webhook signing and enqueueing, idempotency-key recovery after database errors, and ten concurrent requests sharing one idempotency key. CI runs them, plus a Docker build, on every push to `main` and every pull request.

## Limitations

Still to do:

- **Authentication.** Anyone who can reach the API can move money and see every account.
- **More endpoints.** You can't create or list accounts, fetch a single transaction, or list an account's history.
- **Overdraft protection.** A customer account can go negative, which a payments API has to prevent.
- **Fuller responses.** Transaction responses leave out the type, metadata and `created_at`, and balance responses leave out the currency.

## License

[MIT](LICENSE)
