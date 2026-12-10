# PROGRESS

Handoff notes between build runs (slot Dec 9-10 2026).

## Done

### Run 1 (Dec 9, 10:40 AM)
- Python 3.13 / uv project `ledger`: FastAPI + SQLAlchemy 2 (sync, psycopg 3) + Postgres 16.
- Alembic migration 0001: accounts, journal_entries, postings, idempotency_keys; triggers
  for append-only journal, deferred balanced-entry and min-two-postings checks; CHECK
  constraints for overdraft, normal balance, currency; composite FK for posting currency.
- Services: create/list accounts, post_entry (ordered FOR UPDATE locks), transfer,
  reverse_entry, balance as of date, trial balance, integrity verification.
- Idempotency executor (key claimed first in the same transaction; replay; 422 on reuse).
- API with problem+json errors, cursor pagination; CLI (serve, migrate, verify,
  purge-idempotency-keys); Dockerfile, docker-compose, smoke script, bench script.
- Found and fixed a double-spend bug (stale identity-map balances in transfer()).
- CI: lint (ruff, format, mypy strict), pytest against Postgres service, compose smoke.

### Run 2 (Dec 9, 4:40 PM)
- Migration 0002: webhook_endpoints, webhook_events (append-only outbox + public event
  log), webhook_deliveries (status, attempts/max_attempts, next_attempt_at, partial index
  on pending), webhook_attempts (per-attempt log).
- Outbox: `create_account` emits `account.created`, `post_entry` emits `entry.posted` /
  `entry.reversed`, in the same transaction; fan-out by `event_types` and `enabled`.
  Settings reach services through `Session.info["settings"]`.
- `ledger.webhooks.signing`: `t=..,v1=..` HMAC-SHA256 over `t.body`, multi-v1 for secret
  rotation (grace period), constant-time verify with tolerance window.
- Worker (`ledger webhooks-worker`): SKIP LOCKED claim with lease, concurrent sends,
  one transaction to record a batch, attempt number as fencing token, equal-jitter
  exponential backoff, Retry-After, 410 disables endpoint and cancels its queue,
  redirects not followed.
- API: webhook endpoint CRUD, rotate-secret, ping, deliveries list/detail (attempt log),
  redeliver, `/v1/events` log. Reference receiver (`python -m ledger.webhooks.receiver`),
  compose services `webhook-worker` + `webhook-receiver`, smoke checks a signed webhook.
- Eager defaults (RETURNING) on ledger models.
- Bugs found while benchmarking: a claim batch made only of rows for disabled endpoints
  returned [] and made the worker sleep (now loops); stdlib receiver backlog of 5 stalled
  batches (now 128).
- Benchmarks: outbox costs ~3% API throughput; one worker ~466 deliveries/s.

### Run 3 (Dec 9, 10:40 PM)
- Statement reconciliation (`ledger.reconciliation`):
  - `statement.py`: CSV parser (header aliases, BOM, `amount` decimal or `amount_minor`,
    parentheses/thousands separators, ISO 4217 exponents, no silent rounding, duplicate ids,
    all bad lines reported with line numbers).
  - `matching.py`: pure 3-pass matcher (reference+amount where unambiguous; amount within
    date window, earliest-in-window greedy = maximum matching; reference with another
    amount = `amount_mismatch`). Leftovers: `statement_only`, `ledger_only` (in period only).
  - `service.py`: opening balance + per-entry net amounts in one SQL statement (one
    snapshot), boundary-adjusted opening/closing balances, status reconciled/exceptions,
    persists run + items, emits `reconciliation.completed`.
- Migration 0003: `reconciliation_runs`, `reconciliation_items` (append-only triggers,
  item-shape CHECK).
- API: upload (multipart, optional Idempotency-Key, size/line limits), list runs, get run,
  items with kind filter + cursor, `report.csv`. CLI `ledger reconcile` (exit 0/2).
- Smoke script reconciles the cash account (clean, then with a bank fee + CSV report).
- `scripts/bench_reconcile.py`: 10k-line statement reconciles in 1.2 s through the API;
  pure matcher 50k lines in 171 ms.
- Bug found by the new Hypothesis property: picking the closest-date entry among duplicate
  references stole an entry that a reference-less line needed. Ambiguous groups now wait
  for the date pass (regression test added).

## Test status
- 195 tests passing locally (`uv run pytest`, ~17 s), ruff + format + mypy strict clean.
- Smoke script passed locally against API + worker + receiver processes (CI runs the
  compose smoke).

## Next steps (Dec 10 runs; the 10:40 PM run is the final polish)
1. Prometheus metrics (API latency, webhook deliveries by
   status and queue age, reconciliation exceptions) + alert rules; final README polish.
2. Maybe: reconciliation "resolve" workflow (link an adjusting entry to an exception) as a
   separate append-only table.
