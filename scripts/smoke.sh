#!/usr/bin/env bash
# End-to-end smoke test against a running API (default http://localhost:8000).
set -euo pipefail
API="${API:-http://localhost:8000}"
fail() { echo "SMOKE FAIL: $*" >&2; exit 1; }
post() { curl -fsS -X POST "$API$1" -H 'content-type: application/json' "${@:3}" -d "$2"; }
field() { python3 -c "import json,sys; print(json.load(sys.stdin)$1)"; }

for _ in $(seq 1 60); do curl -fsS "$API/readyz" >/dev/null 2>&1 && break; sleep 1; done
curl -fsS "$API/readyz" >/dev/null || fail "API not ready"

run=$(date +%s%N)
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
echo "smoke OK"
