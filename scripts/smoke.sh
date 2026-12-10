#!/usr/bin/env bash
# End-to-end smoke test against a running API (default http://localhost:8000).
set -euo pipefail
API="${API:-http://localhost:8000}"
RECEIVER="${RECEIVER:-http://localhost:9000}"
WORKER_METRICS="${WORKER_METRICS:-http://localhost:9101/metrics}"
# URL the *worker* uses to reach the receiver (inside the compose network by default).
RECEIVER_HOOK_URL="${RECEIVER_HOOK_URL:-http://webhook-receiver:9000/hook}"
fail() { echo "SMOKE FAIL: $*" >&2; exit 1; }
post() { curl -fsS -X POST "$API$1" -H 'content-type: application/json' "${@:3}" -d "$2"; }
field() { python3 -c "import json,sys; print(json.load(sys.stdin)$1)"; }

for _ in $(seq 1 60); do curl -fsS "$API/readyz" >/dev/null 2>&1 && break; sleep 1; done
curl -fsS "$API/readyz" >/dev/null || fail "API not ready"

run=$(date +%s%N)
endpoint=$(post /v1/webhook-endpoints "{\"url\":\"$RECEIVER_HOOK_URL\",\"event_types\":[\"entry.posted\"]}")
secret=$(echo "$endpoint" | field "['secret']")
endpoint_id=$(echo "$endpoint" | field "['id']")
curl -fsS -X POST "$RECEIVER/secret" -d "$secret" >/dev/null || fail "receiver not reachable"
cash=$(post /v1/accounts "{\"code\":\"smoke:$run:cash\",\"name\":\"Cash\",\"type\":\"asset\",\"currency\":\"USD\"}" | field "['id']")
alice=$(post /v1/accounts "{\"code\":\"smoke:$run:alice\",\"name\":\"Alice\",\"type\":\"liability\",\"currency\":\"USD\"}" | field "['id']")
bob=$(post /v1/accounts "{\"code\":\"smoke:$run:bob\",\"name\":\"Bob\",\"type\":\"liability\",\"currency\":\"USD\"}" | field "['id']")

post /v1/entries "{\"description\":\"deposit\",\"postings\":[
  {\"account_id\":\"$cash\",\"direction\":\"debit\",\"amount\":10000,\"currency\":\"USD\"},
  {\"account_id\":\"$alice\",\"direction\":\"credit\",\"amount\":10000,\"currency\":\"USD\"}]}" \
  -H "Idempotency-Key: dep-$run" >/dev/null

body="{\"source_account_id\":\"$alice\",\"destination_account_id\":\"$bob\",\"amount\":2500}"
first=$(post /v1/transfers "$body" -H "Idempotency-Key: t-$run" | field "['id']")
second=$(post /v1/transfers "$body" -H "Idempotency-Key: t-$run" | field "['id']")
[ "$first" = "$second" ] || fail "idempotent replay returned a different entry"

[ "$(curl -fsS "$API/v1/accounts/$alice" | field "['balance']")" = 7500 ] || fail "alice balance"
[ "$(curl -fsS "$API/v1/accounts/$bob" | field "['balance']")" = 2500 ] || fail "bob balance"

code=$(curl -s -o /dev/null -w '%{http_code}' -X POST "$API/v1/transfers" \
  -H 'content-type: application/json' -H "Idempotency-Key: big-$run" \
  -d "{\"source_account_id\":\"$bob\",\"destination_account_id\":\"$alice\",\"amount\":999999}")
[ "$code" = 422 ] || fail "overdraft should be 422, got $code"

[ "$(curl -fsS "$API/v1/reports/trial-balance" | field "['balanced']")" = True ] || fail "trial balance"
[ "$(curl -fsS "$API/v1/reports/integrity" | field "['ok']")" = True ] || fail "integrity"
# The transfer's entry.posted event reaches the receiver, signed, despite its first 503.
for _ in $(seq 1 30); do
  got=$(curl -fsS "$RECEIVER/received" | python3 -c "import json,sys; d=json.load(sys.stdin); print(sum(e['data_id']=='$first' for e in d['events']))")
  [ "$got" = 1 ] && break
  sleep 1
done
[ "$got" = 1 ] || fail "webhook for transfer $first not received: $(curl -fsS "$RECEIVER/received")"
# The success after the receiver's 503 closed the failure streak (no circuit tripped).
state=$(curl -fsS "$API/v1/webhook-endpoints/$endpoint_id" | field "['circuit']['state']")
[ "$state" = closed ] || fail "endpoint circuit should be closed, got $state"
# Reconciliation: a bank statement for the cash account matches the deposit; an extra
# bank fee shows up as an exception and is listed in the CSV report.
today=$(date -u +%F)
stmt=$(mktemp)
printf 'date,amount,reference,description\n%s,100.00,,deposit\n' "$today" >"$stmt"
recon=$(curl -fsS -X POST "$API/v1/accounts/$cash/reconciliations" \
  -F "statement=@$stmt;type=text/csv" -F closing_balance=10000)
[ "$(echo "$recon" | field "['status']")" = reconciled ] || fail "reconciliation: $recon"
printf '%s,-2.50,,bank fee\n' "$today" >>"$stmt"
recon=$(curl -fsS -X POST "$API/v1/accounts/$cash/reconciliations" -F "statement=@$stmt;type=text/csv")
[ "$(echo "$recon" | field "['statement_only']")" = 1 ] || fail "reconciliation exception: $recon"
rid=$(echo "$recon" | field "['id']")
curl -fsS "$API/v1/reconciliations/$rid/report.csv?exceptions_only=true" | grep -q 'statement_only' \
  || fail "reconciliation report"
rm -f "$stmt"
# Metrics: the API reports what it just did (merged across its worker processes) and the
# queue state it reads from Postgres; the worker reports its delivery attempts.
metrics=$(curl -fsS "$API/metrics")
has() { grep -Eq "$1" <<<"$metrics" || fail "metric missing: $1"; }
has '^ledger_http_requests_total\{.*route="/v1/transfers".*status="201"\} [1-9]'
has '^ledger_entries_total\{kind="posted"\} [1-9]'
has '^ledger_idempotent_replays_total\{scope="POST /v1/transfers"\} [1-9]'
has '^ledger_reconciliations_total\{status="exceptions"\} [1-9]'
has '^ledger_state_scrape_success 1'
has '^ledger_webhook_pending_deliveries '
has '^ledger_webhook_open_circuits 0'
has '^ledger_webhook_held_deliveries 0'
curl -fsS "$WORKER_METRICS" | grep -Eq '^ledger_webhook_attempts_total\{outcome="success"\} [1-9]' \
  || fail "worker metrics: no successful attempts"
echo "smoke OK"
