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

## Test status
- 81 tests passing locally (`uv run pytest`), ruff + mypy strict clean.

## Next steps
1. Outbound webhooks: endpoints table, event outbox written in the posting transaction,
   delivery worker (FOR UPDATE SKIP LOCKED), HMAC-SHA256 signature `t=...,v1=...`,
   exponential backoff with jitter, dead after N attempts, redelivery endpoint, tests with
   httpx MockTransport and signature verification helper.
2. Reconciliation: upload statement CSV for an account, match by external_ref then
   amount+date window, persist run + items (matched / statement-only / ledger-only /
   amount mismatch), API + CLI, tests incl. property test that a statement generated from
   the ledger fully matches.
3. Account balance snapshots or metrics (Prometheus) if time; final README polish.
