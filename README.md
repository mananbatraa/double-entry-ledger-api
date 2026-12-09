# double-entry-ledger-api

[![CI](https://github.com/mananbatraa/double-entry-ledger-api/actions/workflows/ci.yml/badge.svg)](https://github.com/mananbatraa/double-entry-ledger-api/actions/workflows/ci.yml)

A payments-style **double-entry ledger** service: FastAPI + Postgres, built the way a
fintech's money core has to be built. Every movement of money is a journal entry whose
debits equal its credits, postings are append-only, balances stay correct under
concurrent writers, and every money-moving request is safe to retry with an
**idempotency key**.

> Status: core ledger is done (accounts, balanced entries, reversals, balances, idempotency,
> DB-level guards, property-based and concurrency tests). Signed outbound webhooks and
> statement reconciliation are next; see [PROGRESS.md](PROGRESS.md).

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

## Running it

```bash
docker compose up --build          # Postgres + migrations + API on :8000
./scripts/smoke.sh                 # end-to-end check against the running API
docker compose exec api ledger verify
```

Locally with [uv](https://docs.astral.sh/uv/):

```bash
uv sync
export LEDGER_DATABASE_URL=postgresql+psycopg://ledger:ledger@localhost:5432/ledger
uv run ledger migrate
uv run ledger serve --port 8000
```

Configuration (env vars, see `.env.example`): `LEDGER_DATABASE_URL`, `LEDGER_DB_POOL_SIZE`,
`LEDGER_TX_MAX_RETRIES`, `LEDGER_IDEMPOTENCY_TTL_HOURS`, `LEDGER_MAX_PAGE_SIZE`,
`LEDGER_LOG_LEVEL`. `ledger purge-idempotency-keys` removes keys past the TTL (run it from
cron).

## Tests

```bash
export LEDGER_TEST_DATABASE_URL=postgresql+psycopg://postgres:postgres@localhost:5432/postgres
uv run pytest            # creates a throwaway database, migrates it, runs everything
uv run ruff check . && uv run ruff format --check . && uv run mypy
```

81 tests, all against real Postgres (the triggers, locks and constraints under test only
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

## Project layout

```
src/ledger/
  domain.py          pure double-entry rules (property-tested)
  services/ledger.py accounts, entries, transfers, reversals, reports
  idempotency.py     exactly-once execution of keyed requests
  db.py              engine, sessions, retrying transaction runner
  models.py          SQLAlchemy models
  api/               FastAPI app, routes, schemas, problem+json errors
  cli.py             ledger serve | migrate | verify | purge-idempotency-keys
migrations/          Alembic (schema + triggers)
scripts/             smoke.sh, bench.py
```
