#!/usr/bin/env bash
# Checks the monitoring profile against a live stack: both scrape targets are up, every
# rule group loaded, every dashboard query evaluates without error, the core panels have
# data, and Grafana serves the provisioned dashboard through a healthy datasource.
# Run after ./scripts/smoke.sh so the counters have values.
set -euo pipefail
PROM="${PROM:-http://localhost:9090}"
GRAFANA="${GRAFANA:-http://localhost:3000}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
fail() { echo "MONITORING FAIL: $*" >&2; exit 1; }

query() {  # instant query; prints the JSON result
  curl -fsS --get "$PROM/api/v1/query" --data-urlencode "query=$1"
}

for _ in $(seq 1 60); do
  up=$(query 'sum(up{job=~"ledger-api|ledger-webhook-worker"})' 2>/dev/null \
    | python3 -c 'import json,sys; r=json.load(sys.stdin)["data"]["result"]; print(r[0]["value"][1] if r else 0)' || echo 0)
  [ "$up" = 2 ] && break
  sleep 2
done
[ "$up" = 2 ] || fail "scrape targets not up: $(curl -fsS "$PROM/api/v1/targets")"
echo "targets up: ledger-api, ledger-webhook-worker"
# rate() needs two samples inside its window: wait for three scrapes of each target.
for _ in $(seq 1 30); do
  scrapes=$(query 'min(count_over_time(up{job=~"ledger-api|ledger-webhook-worker"}[5m]))' \
    | python3 -c 'import json,sys; r=json.load(sys.stdin)["data"]["result"]; print(int(float(r[0]["value"][1])) if r else 0)')
  [ "$scrapes" -ge 3 ] && break
  sleep 2
done
[ "$scrapes" -ge 3 ] || fail "targets scraped only $scrapes time(s)"

expected=$(python3 -c "import yaml; d=yaml.safe_load(open('$ROOT/deploy/prometheus/rules/ledger.yml')); print(sum(len(g['rules']) for g in d['groups']))" 2>/dev/null \
  || grep -cE '^\s+- (alert|record):' "$ROOT/deploy/prometheus/rules/ledger.yml")
loaded=$(curl -fsS "$PROM/api/v1/rules" | python3 -c 'import json,sys; d=json.load(sys.stdin)["data"]["groups"]; print(sum(len(g["rules"]) for g in d))')
[ "$loaded" = "$expected" ] || fail "rules loaded: $loaded, expected $expected"
health=$(curl -fsS "$PROM/api/v1/rules" | python3 -c 'import json,sys; d=json.load(sys.stdin)["data"]["groups"]; print(",".join(r["name"] for g in d for r in g["rules"] if r.get("health") not in ("ok","unknown")))')
[ -z "$health" ] || fail "rules with errors: $health"
echo "rules loaded: $loaded"

# Every dashboard query must evaluate; these must also return data after the smoke test.
must_have_data='ledger_http_requests_total|ledger_entries_total|ledger_webhook_pending_deliveries|ledger_webhook_attempts_total|ledger_reconciliations_total'
python3 -c "
import json
d = json.load(open('$ROOT/deploy/grafana/dashboards/ledger.json'))
for p in d['panels']:
    for t in p.get('targets', []):
        print(t['expr'].replace('\$__rate_interval', '5m').replace('\n', ' '))
" | while IFS= read -r expr; do
  out=$(query "$expr") || fail "query failed: $expr"
  status=$(python3 -c 'import json,sys; print(json.load(sys.stdin)["status"])' <<<"$out")
  [ "$status" = success ] || fail "query error: $expr -> $out"
  if grep -Eq "$must_have_data" <<<"$expr"; then
    n=$(python3 -c 'import json,sys; print(len(json.load(sys.stdin)["data"]["result"]))' <<<"$out")
    if [ "$n" -eq 0 ]; then
      metric=$(grep -oE 'ledger_[a-z_]+' <<<"$expr" | head -1)
      echo "diagnostics for $metric:" >&2
      query "count_over_time(${metric}[5m])" >&2; echo >&2
      query "$metric" >&2; echo >&2
      for _ in 1 2 3 4; do curl -fsS "${API:-http://localhost:8000}/metrics" | grep "^$metric" >&2 || echo "(absent)" >&2; done
      fail "no data for: $expr"
    fi
  fi
done
echo "dashboard queries evaluate"

for _ in $(seq 1 30); do
  curl -fsS "$GRAFANA/api/dashboards/uid/ledger-overview" >/dev/null 2>&1 && break
  sleep 2
done
title=$(curl -fsS "$GRAFANA/api/dashboards/uid/ledger-overview" | python3 -c 'import json,sys; print(json.load(sys.stdin)["dashboard"]["title"])') \
  || fail "dashboard not provisioned"
[ "$title" = "Ledger overview" ] || fail "dashboard title: $title"
curl -fsS "$GRAFANA/api/datasources/uid/prometheus/health" | grep -q '"status":"OK"' \
  || fail "Grafana datasource unhealthy"
echo "grafana: dashboard provisioned, datasource healthy"
echo "monitoring OK"
