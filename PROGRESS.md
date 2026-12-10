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

## Test status
- 135 tests passing locally (`uv run pytest`, ~12 s), ruff + format + mypy strict clean.
- Smoke script passed locally against API + worker + receiver processes (Docker image
  builds cannot download packages in the sandbox; CI runs the compose smoke).

## Next steps
1. Reconciliation: upload statement CSV for an account, match by external_ref then
   amount+date window, persist run + items (matched / statement-only / ledger-only /
   amount mismatch), API + CLI, tests incl. property test that a statement generated from
   the ledger fully matches.
   Emit a `reconciliation.completed` webhook.
2. Prometheus metrics (deliveries by status, queue age, API latency) if time; final
   README polish.
