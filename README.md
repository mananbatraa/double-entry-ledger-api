# double-entry-ledger-api

[![CI](https://github.com/mananbatraa/double-entry-ledger-api/actions/workflows/ci.yml/badge.svg)](https://github.com/mananbatraa/double-entry-ledger-api/actions/workflows/ci.yml)

A payments-style **double-entry ledger** service: FastAPI + Postgres, built the way a
fintech's money core has to be built. Every movement of money is a journal entry whose
debits equal its credits, postings are append-only, balances stay correct under
concurrent writers, every money-moving request is safe to retry with an
**idempotency key**, and every change is announced through **signed, retried webhooks**
written by a transactional outbox. A **reconciliation** job matches external bank or
processor statements (CSV) against the ledger and records every exception.

> Status: feature-complete for this build: core ledger, authorization holds, idempotency, signed webhooks with
> per-endpoint fairness and circuit breakers, statement reconciliation, Prometheus
> metrics with tested alert rules and a Grafana dashboard, and scoped API keys. Build notes in
> [PROGRESS.md](PROGRESS.md).

## Highlights

| Concern | How it is handled |
|---|---|
| Who may move money | Every `/v1` route needs a scoped API key (`ledger:read`, `ledger:write`, `webhooks:*`, `reconciliation:*`, `api_keys:manage`); only a SHA-256 digest is stored, revocation is immediate, and idempotency keys are namespaced per API key |
| Entries must balance | Validated in Python **and** by a deferred Postgres constraint trigger checked at `COMMIT`, per currency |
| History is immutable | `UPDATE`/`DELETE` on `journal_entries` and `postings` are rejected by triggers; corrections are **reversal entries** |
| Authorize now, capture later | **Holds** reserve funds on an account (`available = balance - held`); full or partial capture, void, automatic expiry; the no-overdraft `CHECK` counts reserved money as spent |
| Concurrent balance updates | Touched account rows are locked `FOR UPDATE` in ascending id order (no deadlocks), plus a `CHECK` constraint that forbids overdraft |
| Retries | `Idempotency-Key` header: exactly-once execution, stored response replayed, key reuse with a different body rejected |
| Currency safety | Integer minor units only; composite FK `(account_id, currency)` makes a posting in the wrong currency impossible |
| Auditability | Historical balance at any date from postings; `GET /v1/reports/integrity` recomputes every cached balance |
| Transient conflicts | Serialization failures and deadlocks are retried with jittered backoff; exhaustion maps to `503` |
| Matching the outside world | Statement CSV reconciliation: reference, then amount + date window (a provably maximum matching), then reference with a different amount; boundary-adjusted opening/closing balance check; append-only runs and items, CSV exception report |
| Operating it | Prometheus metrics counted only on commit, merged across uvicorn processes; queue state read from Postgres at scrape time; SLO burn-rate and webhook alerts with promtool tests and a runbook; provisioned Grafana dashboard |
| Notifying other systems | Transactional outbox (event row commits with the entry), `SKIP LOCKED` worker pool, HMAC-SHA256 signatures with secret rotation, exponential backoff, dead-lettering and redelivery |
| One bad receiver | Per-endpoint share of every batch and a per-endpoint circuit breaker (held deliveries spend no attempts, one half-open probe at a time): a healthy endpoint's p99 stayed at 74 ms next to a refusing one with 2,000 overdue retries, down from 3.9 s |

## Architecture

```mermaid
flowchart LR
    client([Client]) -->|HTTP + API key<br/>+ Idempotency-Key| authn[API key + scope check]
    authn --> api[FastAPI routes]
    api --> idem[Idempotency executor<br/>keys per API key]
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
    cli[ledger CLI<br/>migrate / verify / purge / api-keys] --> pg
    svc -->|same transaction| outbox[(webhook_events +<br/>webhook_deliveries)]
    outbox --- pg
    worker[webhooks-worker xN<br/>FOR UPDATE SKIP LOCKED] -->|claim with lease| outbox
    worker -->|POST + Ledger-Signature| rx([Receivers])
    stmt([Bank statement CSV]) -->|upload or ledger reconcile| recon[Reconciliation<br/>parse, match, persist]
    recon -->|one snapshot read| pg
    recon -->|reconciliation.completed| outbox
    prom[Prometheus<br/>rules + alerts] -->|/metrics| api
    prom -->|:9101/metrics| worker
    grafana[Grafana] --> prom
```

**Data model**

```mermaid
erDiagram
    accounts ||--o{ postings : "has"
    journal_entries ||--|{ postings : "2+ balanced"
    journal_entries |o--o| journal_entries : "reverses"
    accounts ||--o{ holds : "reserves funds of"
    holds |o--o| journal_entries : "captured as"
    accounts {
        uuid id PK
        text code UK
        enum type "asset|liability|equity|revenue|expense"
        enum normal_balance "debit|credit"
        char3 currency
        bool allow_negative
        bigint debit_total
        bigint credit_total
        bigint held_total "sum of pending holds"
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
    holds {
        uuid id PK
        uuid source_account_id FK
        uuid destination_account_id FK
        bigint amount "> 0"
        enum status "pending|captured|voided|expired"
        bigint captured_amount "1..amount"
        uuid entry_id FK "set by capture"
        timestamptz expires_at
    }
    idempotency_keys {
        text scope PK
        text key PK
        text request_hash
        int response_status
        jsonb response_body
    }
```

Webhooks and reconciliation add their own tables, all written in the same transactions as
the ledger changes they describe (`webhook_events`, `webhook_attempts`, runs and items are
append-only):

```mermaid
erDiagram
    webhook_endpoints ||--o{ webhook_deliveries : "fan-out"
    webhook_events ||--o{ webhook_deliveries : "one per subscribed endpoint"
    webhook_deliveries ||--o{ webhook_attempts : "attempt log"
    accounts ||--o{ reconciliation_runs : "statement for"
    reconciliation_runs ||--|{ reconciliation_items : "matched + exceptions"
    journal_entries |o--o{ reconciliation_items : "ledger side"
    webhook_endpoints {
        uuid id PK
        text url
        text_array event_types "empty = all"
        bool enabled
        text secret "previous_secret during rotation"
        int consecutive_failures "circuit breaker"
        timestamptz circuit_open_until
    }
    webhook_events {
        uuid id PK
        bigint seq UK "commit order, backfill cursor"
        text type
        jsonb payload
    }
    webhook_deliveries {
        uuid id PK
        enum status "pending|succeeded|dead"
        int attempts "fencing token"
        timestamptz next_attempt_at "due time or lease end"
    }
    webhook_attempts {
        bigint id PK
        int attempt
        int status_code
        int duration_ms
    }
    reconciliation_runs {
        uuid id PK
        enum status "reconciled|exceptions"
        text statement_sha256
        date period_start
        date period_end
        bigint adjusted_closing_balance
    }
    reconciliation_items {
        bigint id PK
        enum kind "matched|amount_mismatch|statement_only|ledger_only"
        enum method "reference|amount_date"
        bigint statement_amount
        bigint ledger_amount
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

Every `/v1` route needs an API key (see [Authentication](#authentication)); the scope
column says which. `/healthz`, `/readyz`, `/metrics` and `/docs` are open.

| Method | Path | Notes |
|---|---|---|
| `POST` | `/v1/accounts` | `Idempotency-Key` optional (the code is unique anyway) |
| `GET` | `/v1/accounts`, `/v1/accounts/{id}`, `/v1/accounts/by-code/{code}` | cursor pagination |
| `GET` | `/v1/accounts/{id}/balance?as_of=YYYY-MM-DD` | current or historical balance |
| `GET` | `/v1/accounts/{id}/postings` | account statement, cursor pagination |
| `POST` | `/v1/entries` | balanced journal entry, any number of legs and currencies; **key required** |
| `POST` | `/v1/transfers` | convenience two-leg entry between same-normal-side accounts; **key required** |
| `POST` | `/v1/entries/{id}/reverse` | mirror-image entry; one reversal per entry; optional `effective_date`, never before the original's (default: today, or the original's date if later); **key required** |
| `POST` | `/v1/holds` | reserve funds on the source account, `expires_in_seconds` optional; **key required** |
| `POST` | `/v1/holds/{id}/capture` | post the transfer for all or part (`amount`), release the rest; **key required** |
| `POST` | `/v1/holds/{id}/void` | release without moving money; **key required** |
| `GET` | `/v1/holds`, `/v1/holds/{id}` | filter by `account_id` (the source), `status`, `external_ref` |
| `GET` | `/v1/entries`, `/v1/entries/{id}` | filter by `account_id`, `external_ref` |
| `GET` | `/v1/reports/trial-balance` | debits vs credits per currency |
| `GET` | `/v1/reports/integrity` | recompute cached balances from postings, and held totals from pending holds |
| `POST` | `/v1/webhook-endpoints` | register a URL (+ optional `event_types`); response has the signing `secret`, shown only here |
| `GET`/`PATCH` | `/v1/webhook-endpoints[/{id}]` | list, read, change URL/types, enable/disable |
| `POST` | `/v1/webhook-endpoints/{id}/rotate-secret` | new secret; old one keeps signing for the grace period |
| `POST` | `/v1/webhook-endpoints/{id}/ping` | queue a signed `ping` to that endpoint only |
| `POST` | `/v1/webhook-endpoints/{id}/reset-circuit` | close a tripped circuit breaker: held deliveries go out on the next poll |
| `GET` | `/v1/webhook-endpoints/{id}/deliveries?status=` | delivery history, cursor pagination |
| `GET` | `/v1/webhook-deliveries/{id}` | one delivery with its full attempt log |
| `POST` | `/v1/webhook-deliveries/{id}/redeliver` | send again with a fresh attempt budget |
| `GET` | `/v1/events`, `/v1/events/{id}` | the complete event log in commit order, for backfill |
| `POST` | `/v1/accounts/{id}/reconciliations` | multipart `statement` CSV + optional `date_window_days`, `period_start`, `period_end`, `opening_balance`, `closing_balance`; `Idempotency-Key` optional |
| `GET` | `/v1/accounts/{id}/reconciliations` | the account's runs, newest first |
| `GET` | `/v1/reconciliations/{id}` | run summary: counts, totals, raw and boundary-adjusted balances, `status` |
| `GET` | `/v1/reconciliations/{id}/items?kind=` | matched pairs and exceptions, filter by kind (repeatable) |
| `GET` | `/v1/reconciliations/{id}/report.csv?exceptions_only=` | every item as CSV for a spreadsheet |
| `POST` | `/v1/api-keys` | `{name, scopes, expires_at?}`; response has the `key`, shown only here; `api_keys:manage` |
| `GET` | `/v1/api-keys[/{id}]` | list or read keys (never their secrets); `api_keys:manage` |
| `POST` | `/v1/api-keys/{id}/revoke` | revoke at once; `api_keys:manage` |
| `GET` | `/v1/me` | the calling key and its scopes (any valid key) |
| `GET` | `/healthz`, `/readyz` | liveness, DB readiness |

Interactive docs at `/docs`. Errors are [RFC 9457](https://www.rfc-editor.org/rfc/rfc9457)
`application/problem+json`:

```json
{
  "type": "https://ledger.example/errors/insufficient_funds",
  "title": "Account balance would go negative",
  "status": 422,
  "detail": "account customer:42:wallet has balance 4000 USD; this entry would take it to -1000",
  "extra": {"account_id": "…", "balance": 4000, "held": 0, "available": 4000}
}
```

### Authentication

Clients send `Authorization: Bearer <key>`. A key looks like
`ldgr_3f9c0a1b2c4d_<43 random url-safe chars>`: a fixed prefix that secret scanners can
match, a 12-hex-char public id that finds the row, and 256 random bits.

| Scope | Grants |
|---|---|
| `ledger:read` | accounts, balances, postings, entries, reports, the event log |
| `ledger:write` | create accounts; post entries, transfers and reversals; create, capture and void holds |
| `webhooks:read` / `webhooks:write` | read endpoints and deliveries / create, change, rotate, ping, reset, redeliver |
| `reconciliation:read` / `reconciliation:write` | read runs, items, reports / upload statements |
| `api_keys:manage` | create, list and revoke keys, only with scopes the caller holds itself |

- **No key or a bad key: `401`** with `WWW-Authenticate: Bearer`, and the same body for a
  missing, malformed, unknown, wrong-secret, revoked or expired key. **Wrong scope: `403`**
  `insufficient_scope` naming the scope needed. Authentication runs before body
  validation, so an anonymous caller learns nothing about request schemas.
- **Only `sha256(secret)` is stored**, compared in constant time; an unknown public id
  still pays for a comparison. The plaintext is printed once, at creation.
- **Idempotency keys belong to the API key that sent them** (`(owner, scope, key)` primary
  key): two clients that both pick `Idempotency-Key: 1` neither collide nor see each
  other's stored responses.
- **Revocation takes effect on the next request** (no cache). `last_used_at` is refreshed
  at most once a minute per key (a conditional `UPDATE`), so finding unused keys costs no
  write per request.
- The first key comes from the CLI, which talks to the database directly:

```bash
ledger api-keys create --name ops --scope all            # prints the key once
ledger api-keys create --name reporting --scope ledger:read --expires-in-days 90 -q
ledger api-keys list                                     # never shows secrets
ledger api-keys revoke 3f9c0a1b2c4d                      # by public id or id
```

`LEDGER_AUTH_ENABLED=false` turns authentication off (every caller gets every scope) for
local experiments only. `tests/test_auth.py` reads the OpenAPI document and checks that
every `/v1` operation declares a scope (reads `:read`, writes `:write`) and actually
answers `401` without a key, so a new route cannot ship unprotected.

### Example

```bash
export KEY=$(docker compose exec -T api ledger api-keys create --name demo --scope all -q)
H="Authorization: Bearer $KEY"

# chart of accounts
curl -s localhost:8000/v1/accounts -H "$H" -H 'content-type: application/json' \
  -d '{"code":"assets:bank","name":"Bank","type":"asset","currency":"USD"}'
curl -s localhost:8000/v1/accounts -H "$H" -H 'content-type: application/json' \
  -d '{"code":"customer:42:wallet","name":"Wallet 42","type":"liability","currency":"USD"}'

# customer deposit of $100.00: bank (asset) debit, wallet (liability) credit
curl -s localhost:8000/v1/entries -H "$H" -H 'content-type: application/json' \
  -H 'Idempotency-Key: deposit-8f3a' \
  -d '{"description":"card deposit","external_ref":"ch_123","postings":[
        {"account_id":"<bank>","direction":"debit","amount":10000,"currency":"USD"},
        {"account_id":"<wallet>","direction":"credit","amount":10000,"currency":"USD"}]}'
```

## Holds (authorize, then capture)

A card payment, a hotel deposit or a marketplace order is not one movement of money: the
funds are reserved first and moved later, for the same amount or less, or never.

```bash
# reserve $60.00 of the wallet for an order; balance stays 10000, available drops to 4000
curl -s localhost:8000/v1/holds -H "$H" -H 'content-type: application/json' \
  -H 'Idempotency-Key: order-9-auth' \
  -d '{"source_account_id":"<wallet>","destination_account_id":"<merchant>",
       "amount":6000,"expires_in_seconds":86400,"external_ref":"order-9"}'

# ship part of it: $45.00 moves, the other $15.00 is available again
curl -s localhost:8000/v1/holds/<hold>/capture -H "$H" -H 'content-type: application/json' \
  -H 'Idempotency-Key: order-9-capture' -d '{"amount":4500}'
```

```mermaid
stateDiagram-v2
    [*] --> pending: POST /v1/holds<br/>held += amount
    pending --> captured: capture<br/>posts an entry, releases the rest
    pending --> voided: void
    pending --> expired: expires_at passed
    captured --> [*]
    voided --> [*]
    expired --> [*]
```

- **Not a journal entry.** A hold changes no balance, so it never shows up in postings,
  statements, reconciliation or the trial balance. Only the capture posts an entry (undo
  it with a normal reversal, which is a refund).
- **Reserved money is protected in the database too.** Every account row carries
  `held_total`; the overdraft `CHECK` requires `balance >= held_total`, so no entry,
  reversal or second hold can spend it, not even raw SQL. `ledger verify` recomputes
  `held_total` from the pending holds.
- **Exactly one ending.** Capture, void and expiry lock the hold row first; whoever comes
  second gets `409 hold_not_pending` (with the `entry_id` if it was captured) or
  `409 hold_expired`. A trigger rejects changing a resolved hold or the terms of a pending
  one, and deleting any.
- **Expiry does not depend on a cron job being on time.** A hold past `expires_at` (judged
  by the database's clock) can no longer be captured, swept or not, and a payment that
  finds the account short releases that account's overdue holds before giving up.
  `ledger expire-holds` (`--interval 5` keeps it running; compose does) returns the rest
  and sends the `hold.expired` events. Any number can run: rows are taken with
  `SKIP LOCKED`.
- **Refused early.** Both accounts must share a currency and a normal side, as for a
  transfer, and that is checked when the hold is made, not when it is captured.

## Webhooks

Event types: `account.created`, `entry.posted`, `entry.reversed`, `hold.created`,
`hold.captured`, `hold.voided`, `hold.expired`,
`reconciliation.completed` (plus `ping` on request).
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

**Fairness.** One broken receiver must not delay everyone else's events. Two mechanisms,
both per endpoint:

- *Fair share.* A claim takes each endpoint's oldest due rows through a `LATERAL ...
  LIMIT` subquery (`LEDGER_WEBHOOK_MAX_PER_ENDPOINT`, default 10, over a partial index on
  `(endpoint_id, next_attempt_at)`), then the oldest of those up to the batch size. A
  backlog of overdue retries for one endpoint can no longer fill whole batches ahead of
  another endpoint's fresh event. The share is per worker per poll.
- *Circuit breaker.* After `LEDGER_WEBHOOK_CIRCUIT_FAILURE_THRESHOLD` (default 5)
  consecutive failed attempts the endpoint's circuit opens: its due deliveries are
  **held**, spending no attempts, for `LEDGER_WEBHOOK_CIRCUIT_COOLDOWN_SECONDS` (30 s,
  doubled after each failed probe, capped by `..._COOLDOWN_MAX_SECONDS`, 15 min). Then it
  is half-open: exactly one probe goes out (a conditional `UPDATE` on the endpoint row
  makes competing workers agree on who sends it). Any success closes the circuit. A long
  outage therefore costs a probe every few minutes instead of burning every delivery's
  attempt budget into `dead`. Changing the URL, re-enabling the endpoint or
  `POST .../reset-circuit` closes it by hand. Endpoints show `circuit.state`
  (`closed`/`open`/`half_open`), `consecutive_failures` and `open_until`.

| Circuit | Claims for that endpoint |
|---|---|
| closed | up to the fair share per batch |
| open (`open_until` in the future) | none; deliveries are held and do not count as worker backlog |
| half-open (`open_until` passed) | one probe; success closes, failure re-opens with double the cooldown |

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
        raise ValueError("stale timestamp")  # blocks replay of captured requests
    expected = hmac.new(secret.encode(), f"{t}.".encode() + raw_body, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, v) for k, v in parts if k == "v1"):
        raise ValueError("bad signature")
```

`src/ledger/webhooks/receiver.py` is a runnable reference receiver (signature check,
dedupe by event id), used by the compose stack and the end-to-end test.

## Reconciliation

A bank (or card processor, or PSP) sends a statement for an account; the ledger has its own
view of the same money. `POST /v1/accounts/{id}/reconciliations` (or
`ledger reconcile statement.csv --account assets:bank:operating`) compares them and stores
the result.

```csv
date,amount,reference,description
2026-12-02,25.00,dep-1,Customer deposit
2026-12-04,-12.00,,Card payout
2026-12-09,-3.00,fee-dec,Monthly fee
```

**Statement format.** Header row required. `date` (ISO), and exactly one of `amount`
(decimal in major units; `-`, `(12.34)` and `1,234.56` accepted; more decimals than the
currency has is an error, never rounded) or `amount_minor` (integer). Optional
`reference`, `description`, `id` (duplicates rejected). Aliases such as `posted_date`,
`memo`, `transaction_id` work too. A positive amount raises the account's balance in its
normal direction, which is how a statement for that account reads (a deposit on a bank
asset, a top-up on a wallet liability). Every invalid line is reported at once with its
line number. Amount exponents follow ISO 4217 (JPY 0, KWD 3).

**Ledger side.** Each journal entry's *net* effect on the account, dated by its
`effective_date`, read together with the opening balance in **one SQL statement**, so the
run sees one consistent snapshot even while entries are being posted.

**Matching**, strongest evidence first:

```mermaid
flowchart TD
    s[statement lines + ledger entries] --> p1{"same reference + amount,<br/>no more entries than lines?"}
    p1 -->|yes| m1[matched by reference<br/>dates may differ]
    p1 -->|no or ambiguous| p2{"same amount,<br/>dates within window?"}
    p2 -->|yes, earliest entry in window| m2[matched by amount_date]
    p2 -->|no| p3{"reference names an entry<br/>with another amount?"}
    p3 -->|yes| mm[amount_mismatch]
    p3 -->|no| so[statement_only]
    s -.->|entries in the period left over| lo[ledger_only]
```

1. **Reference + amount** where it leaves no choice. If the same reference and amount were
   booked twice but the statement shows them once, picking one by "closest date" can
   steal the entry another line needs, so ambiguous groups wait for pass 2.
2. **Amount within a date window** (default 3 days). Per amount, lines and entries are
   sorted by date and each line takes the *earliest* entry still inside its window. Because
   every window has the same width this greedy is a maximum matching. A line whose
   reference names entries of other amounts skips this pass, so a short-paid invoice is not
   absorbed by an unrelated entry that happens to have its amount.
3. **Reference with a different amount** becomes an `amount_mismatch` with the difference.

Leftovers are `statement_only` (bank fees, chargebacks, money the ledger never booked) or
`ledger_only` (entries dated in the period that the bank never showed: outstanding
cheques, failed payouts). Entries just outside the period are loaded so drift across the
boundary still matches, but are not reported if unmatched: they belong to the next
statement.

**Balances.** `ledger_opening_balance`/`ledger_closing_balance` are the ledger's own
figures at the period's edges. An entry booked on the 30th that the bank clears on the 1st
of the next statement sits on different sides of the boundary, so the run also stores
**adjusted** balances that move boundary-crossing matches to the statement's side, and
compares those with the `opening_balance`/`closing_balance` printed on the statement. A
run is `reconciled` only if every line matched *and* the stated balances agree; otherwise
`exceptions`. Runs and items are append-only (triggers, like the journal); re-checking a
statement creates a new run.

Two property tests pin the algorithm: a statement generated from any ledger (dates shifted
within the window, references randomly dropped, lines shuffled) always matches
completely, end to end through Postgres including the stated balances; and on random
inputs pass 2 matches exactly as many lines as a brute-force maximum bipartite matching.
The first of them found a real bug in the first version (the closest-date pick among
duplicate references described in pass 1).

## Observability

Prometheus metrics at `GET /metrics` on the API and on `:9101/metrics` of the webhook
worker, 15 alert rules with promtool unit tests, a [runbook](docs/runbook.md) section per
alert, and a provisioned Grafana dashboard:

```bash
docker compose --profile monitoring up -d --build   # + Prometheus :9090, Grafana :3000
```

![Ledger overview dashboard](docs/grafana-ledger-overview.png)

*Local run: `scripts/bench.py` load (about 100 entries/s) with two subscribed endpoints, one
of which refuses connections. The worker spends most of its attempts on the failing
receiver's retries, the due queue grows and the overdue gauge crosses the 2-minute line
that `LedgerWebhookBacklog` pages on. That is the case the alert exists for: add workers
or disable the broken endpoint (see the [runbook](docs/runbook.md#ledgerwebhookbacklog)).*

**Metrics** (`src/ledger/metrics.py`):

| Metric | Type | Labels | Source |
|---|---|---|---|
| `ledger_http_requests_total` | counter | `method`, `route`, `status` | ASGI middleware |
| `ledger_http_request_duration_seconds` | histogram | `method`, `route` | ASGI middleware |
| `ledger_entries_total` | counter | `kind` (posted, reversal) | on commit |
| `ledger_volume_minor_units_total` | counter | `currency` | on commit (sum of debits) |
| `ledger_holds_total` | counter | `event` (created, captured, voided, expired) | on commit |
| `ledger_events_total` | counter | `type` | on commit (outbox writes) |
| `ledger_idempotent_replays_total` | counter | `scope` (ids replaced by `{id}`) | idempotency executor |
| `ledger_auth_failures_total` | counter | `reason` (missing, malformed, unknown, revoked, expired, insufficient_scope) | API key check |
| `ledger_tx_retries_total`, `ledger_tx_retries_exhausted_total` | counter | `sqlstate` | transaction runner |
| `ledger_reconciliations_total` | counter | `status` | on commit |
| `ledger_reconciliation_items_total` | counter | `kind` | on commit |
| `ledger_webhook_attempts_total` | counter | `outcome` (success, http_error, network_error) | worker |
| `ledger_webhook_deliveries_settled_total` | counter | `status`, `reason` (delivered, attempts_exhausted, gone, endpoint_disabled) | worker |
| `ledger_webhook_attempt_duration_seconds` | histogram | | worker |
| `ledger_webhook_stale_results_total` | counter | | worker (fenced results) |
| `ledger_webhook_worker_last_poll_timestamp_seconds` | gauge | | worker loop |
| `ledger_webhook_worker_errors_total` | counter | | worker loop |
| `ledger_webhook_pending_deliveries`, `ledger_webhook_due_deliveries` | gauge | | Postgres, at scrape time |
| `ledger_webhook_oldest_pending_age_seconds`, `ledger_webhook_delivery_lag_seconds` | gauge | | Postgres, at scrape time |
| `ledger_holds_pending`, `ledger_hold_expiry_lag_seconds` | gauge | | Postgres, at scrape time |
| `ledger_webhook_endpoints` | gauge | `enabled` | Postgres, at scrape time |
| `ledger_webhook_held_deliveries`, `ledger_webhook_open_circuits` | gauge | | Postgres, at scrape time |
| `ledger_webhook_circuit_transitions_total` | counter | `to` (open, closed) | worker |
| `ledger_state_scrape_success`, `ledger_state_scrape_duration_seconds` | gauge | | scrape-time collector |

Three details matter for correctness:

- **Counted on commit.** A business counter is queued on the SQLAlchemy session and
  applied in an `after_commit` hook (dropped on rollback). The transaction runner re-runs
  whole transactions on `40001`/`40P01`, so incrementing inline would count a retried
  transfer twice and a rejected one once.
- **Route templates, not paths.** The middleware labels requests with the matched route
  (`/v1/accounts/{account_id}`), and unknown paths share `route="unmatched"`, so a
  scanner cannot create a series per URL. Idempotency scopes get the same treatment.
- **Several worker processes, one view.** `ledger serve --workers N` points
  `PROMETHEUS_MULTIPROC_DIR` at a fresh directory; each uvicorn process writes its
  counters there and `/metrics` merges them, so a scrape is not just whichever process
  answered (a test runs two processes and checks the sum). Queue gauges are read from
  Postgres by whichever process answers, so rules use `max()`, not `sum()`.

**Alerts** (`deploy/prometheus/rules/ledger.yml`; SLO 99.9% non-5xx, multiwindow
burn rates as in the Google SRE workbook):

| Alert | Severity | Fires when |
|---|---|---|
| `LedgerAPIDown` | page | API target down or missing for 2m |
| `LedgerAPIErrorBudgetBurnFast` | page | 5xx ratio above 14.4x budget over 1h and 5m |
| `LedgerAPIErrorBudgetBurnSlow` | ticket | above 6x budget over 6h and 30m, for 15m |
| `LedgerAPIHighLatency` | ticket | p99 of a POST route above 1s for 10m |
| `LedgerTransactionContention` | ticket | any transaction exhausted its conflict retries in 10m |
| `LedgerHoldExpiryStalled` | ticket | a hold is more than 10m past its deadline and still pending, for 5m |
| `LedgerStateScrapeFailing` | ticket | the scrape-time queue queries fail for 5m |
| `LedgerWebhookWorkerDown` | page | worker target down or missing for 2m |
| `LedgerWebhookWorkerStalled` | page | worker up but no completed poll for 2m |
| `LedgerWebhookBacklog` | page | most overdue delivery is more than 2m late, for 5m |
| `LedgerWebhookReceiverFailing` | ticket | an event undelivered for 30m |
| `LedgerWebhookFailureRatioHigh` | ticket | over 50% of at least 20 attempts failed in 15m |
| `LedgerWebhookCircuitOpen` | ticket | an endpoint's circuit breaker open for 15m (deliveries held) |
| `LedgerWebhookDeliveriesDead` | ticket | deliveries gave up in 30m (not counting disabled endpoints) |
| `LedgerReconciliationExceptions` | ticket | a reconciliation run ended with exceptions in the last hour |

Each alert has a firing case and, where a threshold matters, a near-miss case in
`deploy/prometheus/tests/ledger.test.yml` (`promtool test rules`, run in CI). Hand-written
promtool series can hide a typo in a metric or label name, so `tests/test_observability.py`
also checks every selector, label matcher and `by (...)` label in the rules and the
dashboard against the metrics the code actually exports, and that each alert has a test,
a runbook section and a row here. CI's compose job starts Prometheus and Grafana, waits
for both targets to be up, checks that all rules loaded and that every dashboard query
evaluates on the live stack (`scripts/monitoring-check.sh`).

## Running it

```bash
docker compose up --build          # Postgres, migrations, API on :8000, webhook worker,
                                   # hold sweeper, reference receiver on :9000
./scripts/smoke.sh                 # end-to-end check: API keys (401/403/revoke), a signed
                                   # webhook (after a 503 retry), holds, a statement reconciliation
docker compose exec api ledger verify
```

Locally with [uv](https://docs.astral.sh/uv/):

```bash
uv sync
export LEDGER_DATABASE_URL=postgresql+psycopg://ledger:ledger@localhost:5432/ledger
uv run ledger migrate
uv run ledger api-keys create --name dev --scope all   # keep the printed key
uv run ledger serve --port 8000
uv run ledger webhooks-worker       # in another shell; --once processes one batch
uv run ledger expire-holds --interval 5   # likewise; without --interval it sweeps once
```

Configuration is read from environment variables (or a `.env` file; `.env.example` lists
them all). `tests/test_docs.py` checks that this table and `.env.example` name every
setting with its real default.

| Variable | Default | Meaning |
|---|---|---|
| `LEDGER_DATABASE_URL` | `postgresql+psycopg://postgres:postgres@localhost:5432/ledger` | SQLAlchemy URL of the Postgres database |
| `LEDGER_DB_POOL_SIZE` | `10` | connection pool size per process |
| `LEDGER_DB_MAX_OVERFLOW` | `10` | extra connections allowed above the pool under load |
| `LEDGER_TX_MAX_RETRIES` | `5` | retries of a transaction that hit `40001`/`40P01` before answering `503` |
| `LEDGER_IDEMPOTENCY_TTL_HOURS` | `24` | age after which `ledger purge-idempotency-keys` removes a key (run it from cron) |
| `LEDGER_MAX_PAGE_SIZE` | `200` | largest page a list endpoint returns |
| `LEDGER_LOG_LEVEL` | `INFO` | log level |
| `LEDGER_METRICS_ENABLED` | `true` | serve `/metrics` on the API and count requests |
| `LEDGER_AUTH_ENABLED` | `true` | require an API key on every `/v1` route (`false`: local experiments only) |
| `LEDGER_API_KEY_TOUCH_INTERVAL_SECONDS` | `60` | `last_used_at` on a key is refreshed at most this often |
| `LEDGER_HOLD_DEFAULT_TTL_SECONDS` | `604800` | lifetime of a hold that does not ask for one (7 days) |
| `LEDGER_HOLD_MAX_TTL_SECONDS` | `2592000` | longest lifetime a hold may ask for (30 days) |
| `LEDGER_WEBHOOK_ALLOW_HTTP` | `false` | accept plain `http` endpoint URLs (development only) |
| `LEDGER_WEBHOOK_MAX_ATTEMPTS` | `8` | attempts per delivery before it is `dead` |
| `LEDGER_WEBHOOK_BACKOFF_BASE_SECONDS` | `5` | retry n waits about `base * 2^(n-1)` (half jittered) |
| `LEDGER_WEBHOOK_BACKOFF_MAX_SECONDS` | `3600` | cap on one retry delay |
| `LEDGER_WEBHOOK_TIMEOUT_SECONDS` | `10` | HTTP timeout of one attempt |
| `LEDGER_WEBHOOK_LEASE_SECONDS` | `60` | a claimed delivery is invisible to other workers this long |
| `LEDGER_WEBHOOK_BATCH_SIZE` | `50` | deliveries claimed per poll and sent concurrently |
| `LEDGER_WEBHOOK_MAX_PER_ENDPOINT` | `10` | fair share: most deliveries of one endpoint in a batch |
| `LEDGER_WEBHOOK_CIRCUIT_FAILURE_THRESHOLD` | `5` | consecutive failures that open an endpoint's circuit (0 turns the breaker off) |
| `LEDGER_WEBHOOK_CIRCUIT_COOLDOWN_SECONDS` | `30` | first cooldown of an open circuit; doubles after each failed probe |
| `LEDGER_WEBHOOK_CIRCUIT_COOLDOWN_MAX_SECONDS` | `900` | cap on the cooldown |
| `LEDGER_WEBHOOK_POLL_INTERVAL_SECONDS` | `1` | worker sleep when nothing is due |
| `LEDGER_WEBHOOK_SECRET_GRACE_HOURS` | `24` | how long the previous secret keeps signing after a rotation |
| `LEDGER_WEBHOOK_WORKER_METRICS_PORT` | `9101` | the worker's own `/metrics` port (0 turns it off) |
| `LEDGER_RECONCILIATION_MAX_BYTES` | `10485760` | largest statement upload |
| `LEDGER_RECONCILIATION_MAX_LINES` | `50000` | most lines in one statement |
| `LEDGER_RECONCILIATION_WINDOW_DAYS` | `3` | default date window for amount matching |

`PROMETHEUS_MULTIPROC_DIR` overrides the directory `ledger serve --workers N` uses for
per-process metric files.

## Tests

```bash
export LEDGER_TEST_DATABASE_URL=postgresql+psycopg://postgres:postgres@localhost:5432/postgres
uv run pytest            # creates a throwaway database, migrates it, runs everything
uv run ruff check . && uv run ruff format --check . && uv run mypy
```

417 tests (pytest cases, counting parametrized ones), run against real Postgres (the
triggers, locks and constraints under test only exist there):

| Suite | What it proves |
|---|---|
| `test_domain.py` | Hypothesis: constructed balanced entries always validate; perturbing any amount always unbalances; a reversal is balanced and exactly cancels |
| `test_properties.py` | Model-based Hypothesis test: random sequences of multi-leg entries and reversals against Postgres agree with an in-memory model after **every** step; trial balance always zero; balances as of several past and future dates equal the postings in effect by then |
| `test_concurrency.py` | 16 threads x 40 random multi-leg entries in random leg order: no overdraft, money conserved, no deadlock escapes; 30 threads racing to spend one balance: exactly one wins |
| `test_holds.py` | Capture, partial capture, void, expiry, refunds; reserved money refused to transfers, reversals and other holds; overdue holds never capture and never block spending; raw SQL cannot tamper with a hold; 20 racing holds, capture vs void races with **one winner**, mixed load with two sweepers and **no deadlock retries allowed**; Hypothesis: random sequences agree with a model after every step; API, events, metrics, CLI |
| `test_auth.py` | Every `/v1` operation in the OpenAPI document declares a scope and **answers 401 without a key** (mutation-checked); missing/malformed/unknown/wrong-secret/revoked/expired keys all `401` with one body; `403` per scope; auth before body validation; idempotency keys per API key; keys only grant scopes their creator holds; only the digest is stored; `last_used_at` throttling; CLI create/list/revoke |
| `test_idempotency.py` | Replays, key reuse rejected, failures not cached, **20 concurrent duplicates move money exactly once** |
| `test_db_guards.py` | Raw SQL cannot update/delete journal rows, insert an unbalanced entry, post in the wrong currency or overdraw |
| `test_api.py`, `test_ledger_service.py` | Routes, status codes, problem+json, pagination, reversals, `as_of` balances |
| `test_migrations.py` | Upgrade/downgrade round trip; ORM models match the migrated schema (autogenerate diff is empty) |
| `test_infra.py` | Retry on `40001`/`40P01`, 503 on exhausted retries, CLI `verify`/`purge`/`migrate`/`reconcile` |
| `test_signing.py` | Known HMAC vector (checked with `openssl`), tampered body/secret/timestamp rejected, replay window, rotation headers, malformed headers; Hypothesis: round trip holds and any single bit flip fails |
| `test_webhooks.py` | Outbox atomicity (rolled-back entries emit nothing), fan-out by subscription and enabled flag, event payloads equal API bodies, append-only event log, endpoint API (secret shown once), event log pagination, ping |
| `test_webhook_worker.py` | Signed headers, backoff schedule, retry then success, dead after max attempts then redelivery, network errors, redirects not followed, `Retry-After`, `410` disables the endpoint, expired lease reclaimed and stale result fenced, **4 competing workers send each of 40 deliveries exactly once**, commit-order delivery |
| `test_webhook_fairness.py` | Fair share per endpoint, an old backlog cannot starve a new event, due order kept within an endpoint; circuit opens at the threshold and held rows spend no attempts, one half-open probe (**6 competing workers, one probe**), failed probe doubles the cooldown, success closes it, stragglers do not extend it, threshold 0 disables it, `410` on a probe disables the endpoint; reset/URL change/re-enable close it; a worker keeps delivering to a healthy endpoint while another is down; held vs due gauges and transition counters |
| `test_statement.py` | CSV parsing: aliases, BOM, blank lines, parentheses and thousands separators, currency exponents, every bad line reported, duplicate ids; Hypothesis: amount formatting round trip |
| `test_matching.py` | Pure matcher: reference vs window, window boundary, mismatches, reversal sharing a reference, period boundary; Hypothesis: derived statements always match fully, and pass 2 equals a brute-force **maximum bipartite matching** |
| `test_reconciliation.py` | Against Postgres: balances (raw and adjusted), exceptions, normal-side signs, netting entries skipped, append-only runs/items, item shape `CHECK`, webhook payload equals API body, end-to-end Hypothesis property, API upload/list/items/report CSV, idempotent upload, size limit, CLI |
| `test_metrics.py` | Counters apply only after commit (none on rollback, once for a retried transaction), retry/exhaustion counters, entries and volume, route-template labels, `unmatched` and 500 counting, replay scope without ids, queue gauges from Postgres, scrape survives a dead database, every worker outcome, reconciliation counters, **two processes merged into one scrape** |
| `test_observability.py` | Every metric and label used by an alert, recording rule or dashboard panel is exported; every alert has a firing promtool test, a runbook section and a README row; the dashboard JSON matches its generator; every metric is documented |
| `test_docs.py` | Every setting has a README row and a `.env.example` line with its real default (parsed the way pydantic-settings reads it); the alert count quoted here matches the rules file |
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

**API key overhead** (same benchmark, 3,000 keyed transfers, 1,000 wallets, worker
stopped; a later day on a slower VM, so compare the columns, not with the tables above):
runs alternated between `LEDGER_AUTH_ENABLED=false` and `true`, two each. Authentication
adds one short transaction (indexed `SELECT` on `api_keys`) per request.

| auth | transfers/s (run 1, run 2) | p50 ms | p99 ms |
|---|---:|---:|---:|
| off | 233, 247 | 42.8, 40.9 | 201, 192 |
| on | 200, 224 | 34.5, 42.9 | 267, 218 |

About **12% throughput** (240 -> 212/s mean) on the cheapest write path, with the API,
Postgres and the load generator sharing 4 vCPUs; the price of revocation taking effect on
the very next request. A short-TTL cache of verified keys would win most of it back if a
revocation delay of a second or two were acceptable.

**Worker throughput** (`scripts/bench_webhooks.py`: 10,000 queued events, reference
receiver on localhost, batch 50): one worker drains **466 deliveries/s** (claim tx, 50
concurrent POSTs, one record tx per batch). Extra worker threads in the same process
did not help (454/s with 2, 387/s with 4): the single-process Python receiver and the GIL
are the bottleneck there, so scale out with worker processes. Benchmarking also found that
the stdlib HTTP server's default listen backlog of 5 stalled 50-request batches on SYN
retransmits (17 deliveries/s); the reference receiver now uses a backlog of 128.

**One broken receiver** (`scripts/bench_fairness.py`, same VM): the broken endpoint starts
with 2,000 deliveries 10 minutes overdue while a healthy endpoint gets 200 new events at
20/s; one worker, batch 50, 1 s attempt timeout. "Refused" is a closed port (fast
failures); "slow" answers after the timeout, so every attempt costs the full second.

| broken endpoint | worker | healthy p50 | healthy p99 | attempts spent on broken |
|---|---|---:|---:|---:|
| refused | no share, no breaker | 380 ms | 3,943 ms | 4,545 |
| refused | share 10 + breaker 5 | 38 ms | 74 ms | 10 |
| slow | no share, no breaker | 41,870 ms | 44,426 ms | 2,350 |
| slow | share 10 + breaker 5 | 39 ms | 1,017 ms | 10 |

Without the share, overdue retries sort ahead of every fresh event; against a slow
receiver each batch also waits out the timeout, so healthy events queue for 40 s. With
both on, the remaining 1 s tail is the first batch (and each later probe batch) waiting for
the slow endpoint's timeout alongside healthy sends; sending without waiting for the whole
batch would remove it.

**Reconciliation** (`scripts/bench_reconcile.py`, same VM): 10,000 booked bank movements,
a statement with dates drifting 0-3 days, 60% of references kept, 2% of entries missing at
the bank and 1% bank-only fees. The upload (parse, snapshot query, match, insert 10k items,
emit the webhook) takes **1.2 s** (8,400 lines/s) and finds exactly the planted
exceptions: 9,804 matched, 99 statement-only fees, 196 ledger-only. The pure matcher
alone handles 50,000 lines in 171 ms.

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
- **API keys with a fast digest, looked up per request.** Keys are 256-bit random, so
  SHA-256 is enough (bcrypt/argon2 exist to slow guessing of low-entropy passwords) and
  keeps authentication to one indexed `SELECT`. No in-process key cache: a revoked key
  must stop moving money on the next request, not after a TTL. Measured cost on the
  benchmark below: about 12% of keyed-transfer throughput on a 4-vCPU VM that also runs
  Postgres (see Benchmarks).
- **Reversals, not edits.** A mistaken entry is undone by its mirror image, linked through
  a unique `reverses_entry_id`, which also blocks double reversal at the database level.
  A reversal never takes effect before its entry (service check plus an insert trigger).
  Otherwise, undoing an entry dated next month would show the money leaving today and
  arriving later, and `as_of` balances in between could go below zero on an account that
  forbids it.
- **Holds beside the journal, not in it.** The textbook alternative posts each
  authorization to a "pending" account and reverses it later, which doubles the immutable
  history for money that never moved and leaves two balances to explain. One counter on
  the already-locked account row keeps the spend check O(1).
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
- **Reconciliation reports, it does not fix.** A run never posts adjusting entries: a
  bank fee or a short payment needs a human (or a rules engine) to decide which account
  absorbs it, and that decision should be an ordinary, reviewable journal entry. Runs are
  immutable audit records of what was compared and found.
- **Queue gauges from Postgres, not from the worker.** The worker only knows the batch it
  holds; the backlog is a property of the table. Reading it at scrape time (one query on
  the partial index of pending rows, 2 s statement timeout) stays correct with any number
  of workers, including zero, which is exactly when the backlog alert must fire.
- **Circuit state on the endpoint row, not in worker memory.** Every worker sees the same
  breaker, a restart does not forget it, and the probe slot is taken with a conditional
  `UPDATE` so only one worker probes. Results from attempts already in flight when the
  circuit opened add to the failure count but do not extend the cooldown, so a burst of
  stragglers is not mistaken for failed probes.
- **Upload is multipart, matching is synchronous.** 10k lines reconcile in about a second,
  so a background job queue would add moving parts for no gain at this scale; the size
  and line limits keep a request bounded.

## Project layout

```
src/ledger/
  domain.py          pure double-entry rules (property-tested)
  services/          ledger.py (accounts, entries, transfers, reversals, reports),
                     holds.py (authorize, capture, void), hold_release.py (expiry)
  idempotency.py     exactly-once execution of keyed requests (per API key)
  auth.py            API keys: generation, digest, scopes, authenticate
  reconciliation/    statement.py (CSV parser), matching.py (pure 3-pass matcher),
                     service.py (snapshot read, persist run + items)
  webhooks/          signing.py (HMAC), service.py (endpoints, outbox), worker.py
                     (fair claim, circuit breaker, send/record), payloads.py, receiver.py (reference consumer)
  metrics.py         Prometheus metrics, commit-time counters, scrape-time collector
  db.py              engine, sessions, retrying transaction runner
  models.py          SQLAlchemy models
  api/               FastAPI app, routes, schemas, problem+json errors
  cli.py             ledger serve | migrate | verify | purge-idempotency-keys | expire-holds | webhooks-worker | reconcile | api-keys
migrations/          Alembic (schema + triggers)
deploy/prometheus/   prometheus.yml, rules/ledger.yml, tests/ledger.test.yml (promtool)
deploy/grafana/      provisioning + generated dashboard (scripts/gen_dashboard.py)
docs/runbook.md      one section per alert
scripts/             smoke.sh, monitoring-check.sh, gen_dashboard.py, bench*.py
```
