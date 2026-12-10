# double-entry-ledger-api

[![CI](https://github.com/mananbatraa/double-entry-ledger-api/actions/workflows/ci.yml/badge.svg)](https://github.com/mananbatraa/double-entry-ledger-api/actions/workflows/ci.yml)

A payments-style **double-entry ledger** service: FastAPI + Postgres, built the way a
fintech's money core has to be built. Every movement of money is a journal entry whose
debits equal its credits, postings are append-only, balances stay correct under
concurrent writers, every money-moving request is safe to retry with an
**idempotency key**, and every change is announced through **signed, retried webhooks**
written by a transactional outbox.

> Status: core ledger and webhooks are done. Statement reconciliation is next; see
> [PROGRESS.md](PROGRESS.md).

## Highlights

| Concern | How it is handled |
|---|---|
| Entries must balance | Validated in Python **and** by a deferred Postgres constraint trigger checked at `COMMIT`, per currency |
| History is immutable | `UPDATE`/`DELETE` on `journal_entries` and `postings` are rejected by triggers; corrections are **reversal entries** |
| Concurrent balance updates | Touched account rows are locked `FOR UPDATE` in ascending id order (no deadlocks), plus a `CHECK` constraint that forbids overdraft |
| Retries | `Idempotency-Key` header: exactly-once execution, stored response replayed, key reuse with a different body rejected |
| Currency safety | Integer minor units only; composite FK `(account_id, currency)` makes a posting in the wrong currency impossible |
| Auditability | Historical balance at any date from postings; `GET /v1/reports/integrity` recomputes every cached balance |
| Transient conflicts | Serialization failures and deadlocks are retried with jittered backoff; exhaustion maps to `503` |
| Notifying other systems | Transactional outbox (event row commits with the entry), `SKIP LOCKED` worker pool, HMAC-SHA256 signatures with secret rotation, exponential backoff, dead-lettering and redelivery |

## Architecture

```mermaid
flowchart LR
    client([Client]) -->|HTTP + Idempotency-Key| api[FastAPI routes]
    api --> idem[Idempotency executor]
    idem -->|one transaction| svc[Ledger service]
    svc --> domain[Pure domain rules<br/>balanced per currency]
    svc -->|SELECT ... FOR UPDATE<br/>ordered by id| pg[(Postgres)]
    subgraph pg_guards [Postgres guards]
        t1[deferred trigger:<br/>entry balances]
        t2[triggers:<br/>append-only journal]
        c1[CHECK: no overdraft]
        fk[FK: posting currency = account currency]
    end
    pg --- pg_guards
    cli[ledger CLI<br/>migrate / verify / purge] --> pg
    svc -->|same transaction| outbox[(webhook_events +<br/>webhook_deliveries)]
    outbox --- pg
    worker[webhooks-worker xN<br/>FOR UPDATE SKIP LOCKED] -->|claim with lease| outbox
    worker -->|POST + Ledger-Signature| rx([Receivers])
```

**Data model**

```mermaid
erDiagram
    accounts ||--o{ postings : "has"
    journal_entries ||--|{ postings : "2+ balanced"
    journal_entries |o--o| journal_entries : "reverses"
    accounts {
        uuid id PK
        text code UK
        enum type "asset|liability|equity|revenue|expense"
        enum normal_balance "debit|credit"
        char3 currency
        bool allow_negative
        bigint debit_total
        bigint credit_total
        bigint version
    }
    journal_entries {
        uuid id PK
        bigint seq UK "ledger order, cursor"
        date effective_date
        text external_ref
        uuid reverses_entry_id UK
    }
    postings {
        uuid id PK
        bigint seq UK
        uuid entry_id FK
        uuid account_id FK
        enum direction
        bigint amount "> 0"
        char3 currency
    }
    idempotency_keys {
        text scope PK
        text key PK
        text request_hash
        int response_status
        jsonb response_body
    }
```

### Posting an entry (one transaction)

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API
    participant P as Postgres
    C->>A: POST /v1/transfers (Idempotency-Key: k)
    A->>P: SELECT idempotency_keys (scope, k)
    alt key already stored
        P-->>A: stored response
        A-->>C: 201 (Idempotent-Replayed: true)
    else new key
        A->>P: BEGIN; INSERT idempotency_keys (k)  -- concurrent duplicates block here
        A->>P: SELECT accounts ... ORDER BY id FOR UPDATE
        A->>A: validate balance, currency, overdraft
        A->>P: INSERT journal_entries, postings; UPDATE accounts totals
        A->>P: UPDATE idempotency_keys SET response; COMMIT (deferred balance trigger runs)
        A-->>C: 201
    end
```

## API

| Method | Path | Notes |
|---|---|---|
| `POST` | `/v1/accounts` | `Idempotency-Key` optional (the code is unique anyway) |
| `GET` | `/v1/accounts`, `/v1/accounts/{id}`, `/v1/accounts/by-code/{code}` | cursor pagination |
| `GET` | `/v1/accounts/{id}/balance?as_of=YYYY-MM-DD` | current or historical balance |
| `GET` | `/v1/accounts/{id}/postings` | account statement, cursor pagination |
| `POST` | `/v1/entries` | balanced journal entry, any number of legs and currencies; **key required** |
| `POST` | `/v1/transfers` | convenience two-leg entry between same-normal-side accounts; **key required** |
| `POST` | `/v1/entries/{id}/reverse` | mirror-image entry; one reversal per entry; **key required** |
| `GET` | `/v1/entries`, `/v1/entries/{id}` | filter by `account_id`, `external_ref` |
| `GET` | `/v1/reports/trial-balance` | debits vs credits per currency |
| `GET` | `/v1/reports/integrity` | recompute cached balances from postings |
| `POST` | `/v1/webhook-endpoints` | register a URL (+ optional `event_types`); response has the signing `secret`, shown only here |
| `GET`/`PATCH` | `/v1/webhook-endpoints[/{id}]` | list, read, change URL/types, enable/disable |
| `POST` | `/v1/webhook-endpoints/{id}/rotate-secret` | new secret; old one keeps signing for the grace period |
| `POST` | `/v1/webhook-endpoints/{id}/ping` | queue a signed `ping` to that endpoint only |
| `GET` | `/v1/webhook-endpoints/{id}/deliveries?status=` | delivery history, cursor pagination |
| `GET` | `/v1/webhook-deliveries/{id}` | one delivery with its full attempt log |
| `POST` | `/v1/webhook-deliveries/{id}/redeliver` | send again with a fresh attempt budget |
| `GET` | `/v1/events`, `/v1/events/{id}` | the complete event log in commit order, for backfill |
| `GET` | `/healthz`, `/readyz` | liveness, DB readiness |

Interactive docs at `/docs`. Errors are [RFC 9457](https://www.rfc-editor.org/rfc/rfc9457)
`application/problem+json`:

```json
{
  "type": "https://ledger.example/errors/insufficient_funds",
  "title": "Account balance would go negative",
  "status": 422,
  "detail": "account customer:42:wallet has balance 4000 USD; this entry would take it to -1000",
  "extra": {"account_id": "…", "balance": 4000}
}
```

### Example

```bash
# chart of accounts
curl -s localhost:8000/v1/accounts -H 'content-type: application/json' \
  -d '{"code":"assets:bank","name":"Bank","type":"asset","currency":"USD"}'
curl -s localhost:8000/v1/accounts -H 'content-type: application/json' \
  -d '{"code":"customer:42:wallet","name":"Wallet 42","type":"liability","currency":"USD"}'

# customer deposit of $100.00: bank (asset) debit, wallet (liability) credit
curl -s localhost:8000/v1/entries -H 'content-type: application/json' \
  -H 'Idempotency-Key: deposit-8f3a' \
  -d '{"description":"card deposit","external_ref":"ch_123","postings":[
        {"account_id":"<bank>","direction":"debit","amount":10000,"currency":"USD"},
        {"account_id":"<wallet>","direction":"credit","amount":10000,"currency":"USD"}]}'
```

## Webhooks

Event types: `account.created`, `entry.posted`, `entry.reversed` (plus `ping` on request).
An endpoint with an empty `event_types` list gets all of them.

**Outbox.** `post_entry()` and `create_account()` insert the event, and one delivery row per
subscribed endpoint, inside the transaction that changes the ledger. The event exists if
and only if the change committed: no dual write, nothing lost if the API dies after
commit, nothing announced for a rolled-back entry, and an idempotent replay does not emit
twice. `webhook_events` is append-only (trigger), and `GET /v1/events` exposes it so a
consumer that was down can backfill by cursor.

**Delivery.** `ledger webhooks-worker` (run as many as you like) claims due rows with
`FOR UPDATE SKIP LOCKED`, bumps `attempts`, pushes `next_attempt_at` one lease ahead and
commits, then POSTs the batch concurrently with no locks held and records all outcomes in
one more transaction. A worker that dies mid-send loses its lease and the delivery is
picked up again, so delivery is **at least once**: dedupe on `Ledger-Event-Id`. The
attempt number is a fencing token, so a late result from an expired lease cannot
overwrite a newer one.

| Outcome | What happens |
|---|---|
| `2xx` | `succeeded` |
| network error, timeout, `3xx` (redirects are not followed), `4xx`, `5xx` | retry after `base * 2^(n-1)` seconds, half fixed and half jittered, capped at 1 h; `Retry-After` on `429`/`503` is honoured |
| attempts exhausted (default 8, spread over roughly 5 to 11 minutes at the defaults) | `dead`; `POST .../redeliver` re-queues it with a fresh budget |
| `410 Gone` | `dead`, the endpoint is disabled and its queued deliveries are cancelled |

Deliveries are claimed oldest first, so one endpoint sees events in commit order while it
is healthy; after a retry, a later event can overtake an earlier one. Every body carries
`seq`, so receivers that care about order can detect it.

**Request.**

```http
POST /hook HTTP/1.1
Content-Type: application/json
Ledger-Event-Id: 6b0c…            (same on every attempt: dedupe on it)
Ledger-Event-Type: entry.posted
Ledger-Delivery-Id: 1f9e…
Ledger-Delivery-Attempt: 2
Ledger-Signature: t=1765320000,v1=5f2c…[,v1=… during a secret rotation]

{"created_at":"…","data":{…same body as GET /v1/entries/{id}…},"id":"6b0c…","seq":42,"type":"entry.posted"}
```

**Verifying** (`ledger.webhooks.signing.verify` does exactly this):

```python
import hashlib, hmac, time

def verify(secret: str, header: str, raw_body: bytes, tolerance: int = 300) -> None:
    parts = [p.split("=", 1) for p in header.split(",")]
    t = int(next(v for k, v in parts if k == "t"))
    if abs(time.time() - t) > tolerance:
        raise ValueError("stale timestamp")          # blocks replay of captured requests
    expected = hmac.new(secret.encode(), f"{t}.".encode() + raw_body, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, v) for k, v in parts if k == "v1"):
        raise ValueError("bad signature")
```

`src/ledger/webhooks/receiver.py` is a runnable reference receiver (signature check,
dedupe by event id), used by the compose stack and the end-to-end test.

## Running it

```bash
docker compose up --build          # Postgres, migrations, API on :8000, webhook worker,
                                   # reference receiver on :9000
./scripts/smoke.sh                 # end-to-end check incl. a signed webhook (after a 503 retry)
docker compose exec api ledger verify
```

Locally with [uv](https://docs.astral.sh/uv/):

```bash
uv sync
export LEDGER_DATABASE_URL=postgresql+psycopg://ledger:ledger@localhost:5432/ledger
uv run ledger migrate
uv run ledger serve --port 8000
uv run ledger webhooks-worker       # in another shell; --once processes one batch
```

Configuration (env vars, see `.env.example`): `LEDGER_DATABASE_URL`, `LEDGER_DB_POOL_SIZE`,
`LEDGER_TX_MAX_RETRIES`, `LEDGER_IDEMPOTENCY_TTL_HOURS`, `LEDGER_MAX_PAGE_SIZE`,
`LEDGER_LOG_LEVEL`, and for webhooks `LEDGER_WEBHOOK_MAX_ATTEMPTS`,
`LEDGER_WEBHOOK_BACKOFF_BASE_SECONDS`, `LEDGER_WEBHOOK_BACKOFF_MAX_SECONDS`,
`LEDGER_WEBHOOK_TIMEOUT_SECONDS`, `LEDGER_WEBHOOK_LEASE_SECONDS`,
`LEDGER_WEBHOOK_BATCH_SIZE`, `LEDGER_WEBHOOK_POLL_INTERVAL_SECONDS`,
`LEDGER_WEBHOOK_SECRET_GRACE_HOURS` and `LEDGER_WEBHOOK_ALLOW_HTTP` (off by default: only
`https` URLs). `ledger purge-idempotency-keys` removes keys past the TTL (run it from cron).

## Tests

```bash
export LEDGER_TEST_DATABASE_URL=postgresql+psycopg://postgres:postgres@localhost:5432/postgres
uv run pytest            # creates a throwaway database, migrates it, runs everything
uv run ruff check . && uv run ruff format --check . && uv run mypy
```

135 tests, all against real Postgres (the triggers, locks and constraints under test only
exist there):

| Suite | What it proves |
|---|---|
| `test_domain.py` | Hypothesis: constructed balanced entries always validate; perturbing any amount always unbalances; a reversal is balanced and exactly cancels |
| `test_properties.py` | Model-based Hypothesis test: random sequences of multi-leg entries and reversals against Postgres agree with an in-memory model after **every** step; trial balance always zero; historical balance equals current |
| `test_concurrency.py` | 16 threads x 40 random multi-leg entries in random leg order: no overdraft, money conserved, no deadlock escapes; 30 threads racing to spend one balance: exactly one wins |
| `test_idempotency.py` | Replays, key reuse rejected, failures not cached, **20 concurrent duplicates move money exactly once** |
| `test_db_guards.py` | Raw SQL cannot update/delete journal rows, insert an unbalanced entry, post in the wrong currency or overdraw |
| `test_api.py`, `test_ledger_service.py` | Routes, status codes, problem+json, pagination, reversals, `as_of` balances |
| `test_migrations.py` | Upgrade/downgrade round trip; ORM models match the migrated schema (autogenerate diff is empty) |
| `test_infra.py` | Retry on `40001`/`40P01`, 503 on exhausted retries, CLI `verify`/`purge`/`migrate` |
| `test_signing.py` | Known HMAC vector (checked with `openssl`), tampered body/secret/timestamp rejected, replay window, rotation headers, malformed headers; Hypothesis: round trip holds and any single bit flip fails |
| `test_webhooks.py` | Outbox atomicity (rolled-back entries emit nothing), fan-out by subscription and enabled flag, event payloads equal API bodies, append-only event log, endpoint API (secret shown once), event log pagination, ping |
| `test_webhook_worker.py` | Signed headers, backoff schedule, retry then success, dead after max attempts then redelivery, network errors, redirects not followed, `Retry-After`, `410` disables the endpoint, expired lease reclaimed and stale result fenced, **4 competing workers send each of 40 deliveries exactly once**, commit-order delivery |
| `test_webhook_e2e.py` | Real HTTP: API, outbox, worker and the reference receiver; a 503 retry, idempotent replay emits nothing, dedupe on redelivery, wrong secret gets 401 and stays queued |

The double-spend test earned its keep: the first version of `transfer()` read both accounts
before `post_entry()` locked them, and SQLAlchemy's identity map then served the stale,
unlocked balances to the overdraft check, so all 30 racing spends succeeded. The locking
query now uses `populate_existing`.

## Benchmarks

`scripts/bench.py`: 2,000 keyed `POST /v1/transfers`, 16 concurrent clients, API with 4
uvicorn workers, Postgres 16 and the load generator all on one 4-vCPU sandbox VM.
Fewer wallets means more transfers queue on the same row locks.

| wallets | transfers/s | p50 ms | p99 ms | errors |
|---:|---:|---:|---:|---:|
| 1000 | 442 | 17.1 | 114.8 | 0 |
| 10 | 356 | 31.3 | 216.5 | 0 |
| 2 | 232 | 24.6 | 397.2 | 0 |

**Webhook outbox overhead** (same benchmark, later run on the same VM; one subscribed
endpoint vs none, worker stopped so only the outbox write is measured): writing the
event and delivery rows inside each transfer's transaction costs about 3% throughput.

| wallets | no endpoint, transfers/s | one endpoint, transfers/s |
|---:|---:|---:|
| 1000 | 401 | 388 |
| 10 | 262 | 254 |
| 2 | 204 | 185 |

**Worker throughput** (`scripts/bench_webhooks.py`: 10,000 queued events, reference
receiver on localhost, batch 50): one worker drains **466 deliveries/s** (claim tx, 50
concurrent POSTs, one record tx per batch). Extra worker threads in the same process
did not help (454/s with 2, 387/s with 4): the single-process Python receiver and the GIL
are the bottleneck there, so scale out with worker processes. Benchmarking also found that
the stdlib HTTP server's default listen backlog of 5 stalled 50-request batches on SYN
retransmits (17 deliveries/s); the reference receiver now uses a backlog of 128.

## Design decisions

- **Row locks over `SERIALIZABLE`.** Each entry touches a handful of known rows, so
  pessimistic `FOR UPDATE` locks in a global order give predictable latency with no
  aborted work; `SERIALIZABLE` would abort and retry hot-account transactions instead.
  Retry-on-`40001`/`40P01` is still in place for anything that does run serializable.
- **Cached balances plus immutable postings.** `accounts.debit_total/credit_total` make a
  balance read O(1); postings remain the source of truth, and `verify` recomputes from
  them. A `CHECK` constraint enforces the no-overdraft rule even if the service has a bug.
- **Debit/credit totals instead of one signed balance.** Both totals are monotonic, which
  makes drift easy to spot and keeps the account's normal side explicit.
- **Defense in depth in the database.** Balance, immutability, currency and overdraft rules
  live in Postgres too, so a bad migration script or a manual `psql` session cannot corrupt
  the books.
- **Idempotency key inserted first.** Claiming the key at the start of the operation's own
  transaction makes concurrent duplicates block on the unique index and then replay, giving
  exactly-once without a separate lock service. Only successes are stored, so a client can
  retry a request that failed validation.
- **Reversals, not edits.** A mistaken entry is undone by its mirror image, linked through
  a unique `reverses_entry_id`, which also blocks double reversal at the database level.
- **Integers in minor units** everywhere; `bigint` overflow is checked before writing.
- **Outbox in Postgres, not a broker.** The event must commit atomically with the money
  movement, and the ledger already has Postgres. `SKIP LOCKED` makes the table a
  multi-consumer queue; a broker can be added later behind the same outbox.
- **Lease instead of holding a lock during HTTP.** Holding a row lock (and a connection)
  across a 10 s timeout would cap concurrency at the pool size; a lease plus the attempt
  number as a fencing token gives the same safety without that.
- **Signature over `timestamp.body`, Stripe-style.** Binding the timestamp into the MAC
  makes the replay window enforceable, and multiple `v1` values allow zero-downtime
  secret rotation. Secrets are stored in plaintext because HMAC needs them; in production
  they would be encrypted at rest with a KMS key.

## Project layout

```
src/ledger/
  domain.py          pure double-entry rules (property-tested)
  services/ledger.py accounts, entries, transfers, reversals, reports
  idempotency.py     exactly-once execution of keyed requests
  webhooks/          signing.py (HMAC), service.py (endpoints, outbox), worker.py
                     (claim/send/record), payloads.py, receiver.py (reference consumer)
  db.py              engine, sessions, retrying transaction runner
  models.py          SQLAlchemy models
  api/               FastAPI app, routes, schemas, problem+json errors
  cli.py             ledger serve | migrate | verify | purge-idempotency-keys | webhooks-worker
migrations/          Alembic (schema + triggers)
scripts/             smoke.sh, bench.py, bench_webhooks.py
```
