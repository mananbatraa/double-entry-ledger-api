# Runbook

One section per alert in [`deploy/prometheus/rules/ledger.yml`](../deploy/prometheus/rules/ledger.yml).
`page` alerts need a human now; `ticket` alerts need one today. Every alert has a promtool
test in [`deploy/prometheus/tests/ledger.test.yml`](../deploy/prometheus/tests/ledger.test.yml).
The "Ledger overview" Grafana dashboard (`docker compose --profile monitoring up -d`,
http://localhost:3000) has a panel for each signal below.

## LedgerAPIDown

**Page.** Prometheus cannot scrape the API.

1. `docker compose ps api` / `kubectl get pods`: is the process running and healthy (`/healthz`)?
2. If it restarts in a loop, read its logs: a bad `LEDGER_DATABASE_URL` or a migration that
   has not run (`ledger migrate`) are the usual causes.
3. If it runs but `/metrics` fails, check that `PROMETHEUS_MULTIPROC_DIR` is writable
   (`ledger serve --workers N` creates a temporary directory by default).

## LedgerAPIErrorBudgetBurnFast

**Page.** More than 1.44% of requests answered 5xx over the last hour and the last 5 minutes:
at this rate 2% of the monthly error budget goes every hour.

1. "Responses/s by status" panel: which status? `503 contention` means retries exhausted
   (see [LedgerTransactionContention](#ledgertransactioncontention)); `500 database_error`
   means Postgres is failing.
2. "Requests/s by route": is one route responsible?
3. Check Postgres health (connections, disk, replication). The API returns problem+json
   bodies; the `type` field names the error.

## LedgerAPIErrorBudgetBurnSlow

**Ticket.** More than 0.6% of requests failed over 6 hours (confirmed over 30 minutes).
Same investigation as the fast burn, without the urgency: look for a route or client that
fails steadily.

## LedgerAPIHighLatency

**Ticket.** p99 of a write route is above 1 s for 10 minutes.

1. "Transaction conflicts" panel: retries rising means contention on hot accounts; each
   retry adds a backoff.
2. Long-running transactions holding row locks: `SELECT pid, now() - xact_start, query FROM
   pg_stat_activity WHERE state <> 'idle' ORDER BY 2 DESC;`
3. Connection pool exhaustion: raise `LEDGER_DB_POOL_SIZE` / `LEDGER_DB_MAX_OVERFLOW` or
   add API replicas.

## LedgerTransactionContention

**Ticket.** Transactions still conflicted (serialization failure `40001` or deadlock `40P01`)
after `LEDGER_TX_MAX_RETRIES` retries, and the client got `503 contention`.

1. Clients should retry with the same `Idempotency-Key`; nothing is lost.
2. Deadlocks (`40P01`) should not happen, because postings lock accounts in id order. If
   they do, find the code path that locks out of order.
3. Many writes to one account (a house account, a fee account) serialize on its row lock.
   Shard the account (several sub-accounts) or batch postings into it.

## LedgerStateScrapeFailing

**Ticket.** The API's scrape-time queries (webhook queue state) are failing, so the backlog
alerts below cannot fire. Usually a statement timeout (2 s) on an overloaded database, or
permissions. Run the query in `ledger/metrics.py` (`_STATE_SQL`) by hand.

## LedgerWebhookWorkerDown

**Page.** The webhook worker is not scrapeable. Events still commit to the outbox, so
nothing is lost, but receivers get nothing until it is back. Restart it
(`ledger webhooks-worker`); several workers can run at once (`SKIP LOCKED`).

## LedgerWebhookWorkerStalled

**Page.** The worker process answers scrapes but has not finished a poll for 2 minutes:
its loop is stuck, most likely on a database call. Check its logs and
`pg_stat_activity` for its connection, then restart it. Leased deliveries become due again
after `LEDGER_WEBHOOK_LEASE_SECONDS`, so a restart loses nothing.

## LedgerWebhookBacklog

**Page.** Deliveries are more than 2 minutes overdue: workers are not keeping up.

1. "Queue" and "Attempt latency" panels: slow receivers hold the batch (each attempt can
   take up to `LEDGER_WEBHOOK_TIMEOUT_SECONDS`). Deliveries held by an open circuit are
   not counted here (see `LedgerWebhookCircuitOpen`).
2. Scale out: run more workers, or raise `LEDGER_WEBHOOK_BATCH_SIZE`.
3. If one receiver is slow, lower its timeout or disable the endpoint
   (`PATCH /v1/webhook-endpoints/{id}` with `enabled: false`) and redeliver later.

## LedgerWebhookReceiverFailing

**Ticket.** An event has gone undelivered for 30 minutes: a receiver keeps failing and the
delivery is backing off. Look up the failing endpoint with
`GET /v1/webhook-endpoints/{id}/deliveries?status=pending` and the attempt log in
`GET /v1/webhook-deliveries/{id}`; contact its owner. After
`LEDGER_WEBHOOK_MAX_ATTEMPTS` the delivery goes dead and can be redelivered.

## LedgerWebhookCircuitOpen

**Ticket.** An endpoint failed `LEDGER_WEBHOOK_CIRCUIT_FAILURE_THRESHOLD` attempts in a row
and every probe since has failed for 15 minutes. Its due deliveries are held (they spend
no attempts and do not count toward `LedgerWebhookBacklog`); other endpoints are not
affected.

1. Find it: `GET /v1/webhook-endpoints` shows `circuit.state` (`open` or `half_open`),
   `consecutive_failures` and `open_until`; the attempt log of its latest delivery
   (`GET /v1/webhook-endpoints/{id}/deliveries`) shows the error.
2. Contact the endpoint's owner. Once the receiver is fixed, send the held deliveries now
   with `POST /v1/webhook-endpoints/{id}/reset-circuit` instead of waiting for the next
   probe (the cooldown doubles per failed probe, up to
   `LEDGER_WEBHOOK_CIRCUIT_COOLDOWN_MAX_SECONDS`).
3. If the receiver is gone for good, disable the endpoint; its queue goes dead and can be
   redelivered after it is enabled again.

## LedgerWebhookFailureRatioHigh

**Ticket.** More than half of webhook attempts failed over 15 minutes (with at least 20
attempts, so one failing endpoint on a quiet day does not fire it). "Attempts/s by
outcome" separates `http_error` (receiver answered non-2xx) from `network_error`
(DNS, TLS, timeout, refused).

## LedgerWebhookDeliveriesDead

**Ticket.** Deliveries were given up on: attempts exhausted or the receiver answered
`410 Gone` (which also disables the endpoint). Once the receiver is fixed, redeliver with
`POST /v1/webhook-deliveries/{id}/redeliver`. Deliveries cancelled because an operator
disabled the endpoint do not count.

## LedgerHoldExpiryStalled

**Ticket.** A hold is more than 10 minutes past `expires_at` and still pending, so nothing
is running `ledger expire-holds`, or it is failing. Customers are not blocked from
spending: an expired hold cannot be captured, and a payment that needs the money releases
it. But `available` reads too low and `hold.expired` events are late.

1. Is the sweeper up (`docker compose ps hold-sweeper`), and what do its logs say? It
   retries after a database error, logged as "hold expiry sweep failed".
2. Catch up by hand with `ledger expire-holds`; it is safe next to a running sweeper.
3. If it runs and still lags, a long transaction is probably holding the account rows:
   look for old `xact_start` values in `pg_stat_activity`.

## LedgerReconciliationExceptions

**Ticket.** A statement reconciliation finished with exceptions. Open the run
(`GET /v1/reconciliations/{id}/items?kind=statement_only` and the other exception kinds,
or `report.csv?exceptions_only=true`). Typical causes: bank fees not yet booked
(`statement_only`), entries the bank has not settled (`ledger_only`), or a wrong amount
(`amount_mismatch`). Post an adjusting entry and reconcile again.
