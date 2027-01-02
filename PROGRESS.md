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

### Run 4 (Dec 10, 10:40 AM)
- `ledger.metrics`: Prometheus counters/histograms (HTTP by route template, entries,
  volume per currency, outbox events, idempotent replays, tx retries/exhaustion,
  reconciliations and items, webhook attempts/settled/stale/latency, worker last poll and
  errors) plus a scrape-time collector reading queue state from Postgres (pending, due,
  oldest pending age, delivery lag, endpoints, scrape success).
- Business counters are queued on the session and applied in `after_commit` (dropped on
  rollback), so retried transactions count once. Idempotency scope labels replace UUIDs
  with `{id}`; unknown paths share `route="unmatched"`.
- `ledger serve --workers N` sets `PROMETHEUS_MULTIPROC_DIR` (fresh temp dir) so /metrics
  merges all uvicorn processes (subprocess test proves the sum). `*_created` series off.
- Worker serves metrics on :9101 (`LEDGER_WEBHOOK_WORKER_METRICS_PORT`); compose uses it as
  the worker healthcheck. `LEDGER_METRICS_ENABLED` turns the API side off.
- `deploy/prometheus`: 6 recording + 13 alert rules (multiwindow SLO burn, latency,
  contention, worker down/stalled, backlog, receiver failing, failure ratio, dead
  deliveries, reconciliation exceptions, state scrape failing); promtool tests with firing
  and near-miss cases; `docs/runbook.md` section per alert.
- Grafana dashboard generated by `scripts/gen_dashboard.py`; compose `monitoring` profile
  (Prometheus 3.5 + Grafana 12.1); `scripts/monitoring-check.sh` (targets up, all rules
  loaded and healthy, every dashboard query evaluates, core panels have data, Grafana
  dashboard + datasource health). CI: new `rules` job; compose-smoke runs the check.
- `tests/test_observability.py`: every metric/label used by rules and panels is exported
  (mutation-checked: a label typo and a metric typo both fail), every alert has a firing
  promtool test, runbook section and README row; dashboard JSON matches the generator.
- Found while testing on a live stack: the error-ratio recording rules were empty until
  the first 5xx (blank availability panel), now `or vector(0)` with a promtool case; the
  API process also exports the worker's last-poll gauge as 0, so the stalled alert filters
  on `job="ledger-webhook-worker"`.
- CI lesson: `docker compose --profile monitoring up prometheus grafana` re-ran `migrate`
  and recreated the API (counters reset to nothing), so CI uses `--no-deps`.

### Run 5 (Dec 10, 4:40 PM)
- Worker fairness (the run-4 dashboard showed a failing endpoint's retries crowding out
  healthy ones):
  - Fair share: the claim takes each endpoint's oldest due rows through a
    `LATERAL ... LIMIT` (`LEDGER_WEBHOOK_MAX_PER_ENDPOINT`, default 10; new partial index
    `(endpoint_id, next_attempt_at) WHERE pending`), then the oldest of those up to the
    batch size. Ties ordered by created_at, id.
  - Circuit breaker per endpoint (migration 0004: `consecutive_failures`,
    `circuit_open_count`, `circuit_open_until`): opens after
    `LEDGER_WEBHOOK_CIRCUIT_FAILURE_THRESHOLD` (5) consecutive failures; held deliveries
    spend no attempts; cooldown 30 s doubling per failed probe up to 900 s; half-open sends
    exactly one probe (conditional UPDATE on the endpoint row); any success closes it.
    Stragglers in flight when it opened add to the count but do not extend the cooldown.
    Endpoint locks are taken in id order in the record transaction.
  - API: `circuit {state, consecutive_failures, open_until}` on endpoints,
    `POST /v1/webhook-endpoints/{id}/reset-circuit`; URL change and re-enable close it.
  - Metrics: `ledger_webhook_circuit_transitions_total{to}`, scrape-time
    `ledger_webhook_held_deliveries` and `ledger_webhook_open_circuits`; due/lag gauges now
    exclude held rows, so one dead receiver no longer pages `LedgerWebhookBacklog`.
    New ticket alert `LedgerWebhookCircuitOpen` (15m) with promtool test + runbook; Grafana
    "Circuit breakers" panel and held line on "Queue"; smoke checks circuit state + gauges.
- Bug caught by the competing-workers test while building this: with the due check only
  inside the `IN (subquery)`, Postgres' re-check after a lock wait didn't see another
  worker's lease and two workers sent the same delivery. The status/next_attempt_at
  conditions are now repeated on the locked row (comment in `claim`).
- `scripts/bench_fairness.py` (2,000 overdue deliveries on a broken endpoint, 200 healthy
  events at 20/s): refused receiver, healthy p99 3,943 ms -> 74 ms and 4,545 -> 10 attempts
  wasted; slow receiver (1 s timeouts), p50 41.9 s -> 39 ms, p99 44.4 s -> 1.0 s.
  (Bench receiver needed request_queue_size 128, same lesson as run 2.)

### Run 6 (Dec 10, 10:40 PM, final polish)
- README read-through: configuration paragraph replaced by a table (variable, default,
  meaning); second ER diagram for webhook and reconciliation tables; status note and the
  alert count (14, not 13) corrected; test table row for the new suite.
- Drift found and fixed: README missed `LEDGER_DB_MAX_OVERFLOW`; `.env.example` missed
  `LEDGER_DB_MAX_OVERFLOW`, `LEDGER_METRICS_ENABLED`, `LEDGER_WEBHOOK_WORKER_METRICS_PORT`.
- `tests/test_docs.py` (51 cases): every `Settings` field has a README row and an
  `.env.example` line whose value parses (via pydantic) to the real default; the README's
  alert count matches the rules file. Mutation-checked (stale default, missing env line).

### Improvement run (Dec 11, 3:20 AM): scoped API keys
- The API had no authentication: anyone who could reach it could move money. Now every
  `/v1` route needs `Authorization: Bearer ldgr_<public_id>_<secret>` with a scope:
  `ledger:read|write`, `webhooks:read|write`, `reconciliation:read|write`,
  `api_keys:manage` (`ledger.auth`, `api/deps.requires`, `api/keys.py`).
- Migration 0005: `api_keys` (SHA-256 digest only, scopes array, expires/revoked/
  last_used), and `idempotency_keys` gains `owner` in its primary key, so idempotency keys
  are per API key (one client can neither collide with nor replay another's response).
- 401 (one body for missing/malformed/unknown/revoked/expired, `WWW-Authenticate`) vs
  403 `insufficient_scope`; auth runs before body validation; constant-time compare with a
  dummy digest for unknown ids; `last_used_at` touched at most once per interval;
  keys can only grant scopes their creator holds; `ledger_auth_failures_total{reason}`.
- CLI `ledger api-keys create|list|revoke` (bootstraps the first key); API
  `/v1/api-keys` (+ revoke) and `/v1/me`; OpenAPI shows the bearer scheme and
  `x-required-scope` per operation; `LEDGER_AUTH_ENABLED=false` for local experiments.
- `tests/test_auth.py` (29 cases) reads the OpenAPI document: every `/v1` operation must
  declare a scope and answer 401 anonymously (mutation-checked by dropping one route's
  scope). Note: FastAPI 0.166 nests included routers (`app.routes` has `_IncludedRouter`,
  not `APIRoute`), so route introspection goes through the routers or the OpenAPI doc.
- smoke.sh mints a key via `docker compose exec api ledger api-keys create` (or uses
  `LEDGER_API_KEY`) and checks 401/403/revoke; bench scripts take `--api-key`.
- Benchmark: auth costs ~12% keyed-transfer throughput (no key cache, so revocation is
  immediate).

### Improvement run (Dec 28, 1:20 PM): authorization holds
- Two-phase transfers: `POST /v1/holds`, `/capture` (full or partial, rest released),
  `/void`, list/get. `accounts.held_total` + `available`; the overdraft check (service and
  `CHECK`) is now `balance >= held_total`. Migration 0006 (`holds`, guard trigger: terms
  immutable, resolved once, no delete).
- Lock order: hold row, then accounts by id. `post_entry` on a short account releases that
  account's overdue holds while owning the account row, so it takes them with
  `SKIP LOCKED` (waiting there deadlocks: the mixed-load test catches it).
- `ledger expire-holds [--interval N]`, compose service `hold-sweeper`; events
  `hold.created|captured|voided|expired`; metrics `ledger_holds_total{event}`,
  `ledger_holds_pending`, `ledger_hold_expiry_lag_seconds`; alert
  `LedgerHoldExpiryStalled` with promtool test and runbook section.
- `verify` also checks `held_total`, and the CLI now reads one `REPEATABLE READ` snapshot
  (before, writes committed between its queries could be reported as drift).

### Improvement run (Jan 2): reversal dates
- `test_ledger_matches_model` started failing on Jan 1: it compared the balance as of a
  hardcoded Dec 31 2026 with the current one, while reversals are dated today. Dates in it
  are now relative to today, and it checks `as_of` balances on three dates, not one.
- The same look found a product bug: reversing an entry dated in the future was dated
  today, so `as_of` balances in between showed the money leaving before it arrived (-100
  on a no-overdraft account). A reversal now defaults to the later of today and the
  original's date, and an explicit earlier date is a 422. Migration 0007 adds an insert
  trigger with the same rule; reversals already stored are not rewritten.

## Test status
- 417 tests passing locally (`uv run pytest`, ~60 s), ruff + format + mypy strict clean.
- promtool: 21 rules (6 recording, 15 alerts), rule tests SUCCESS (CI `rules` job).
- Smoke passed in run 5 against API, worker and receiver; no runtime code changed since.
- CI green on 82bc431 (lint, test, promtool rules, compose-smoke incl. monitoring check).

## Next steps
Slot finished (Dec 9-10). Ideas for later, not scheduled:
1. Send without waiting for the whole batch (pipeline claims as slots free) to remove the
   remaining 1 s tail behind a slow endpoint's probe.
2. Reconciliation "resolve" workflow as an append-only table (link an exception to the
   adjusting entry that settled it).
3. Resource-level grants for API keys (restrict a key to some accounts), and an optional
   1-2 s verified-key cache to win back the ~12% auth overhead.
4. Holds: incremental authorization, several captures per hold, a Grafana panel.
