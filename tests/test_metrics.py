"""Prometheus metrics: commit-time counters, request middleware, scrape-time queue state,
worker outcomes, and merging across uvicorn worker processes."""

from __future__ import annotations

import datetime as dt
import os
import subprocess
import sys
import textwrap
import threading
import uuid
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY
from prometheus_client.parser import text_string_to_metric_families
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from ledger import metrics
from ledger.api.app import create_app
from ledger.config import Settings
from ledger.db import Database
from ledger.domain import AccountType, Direction, PostingSpec
from ledger.services import ledger as svc
from ledger.webhooks import service as wh
from tests.conftest import Factory
from tests.webhook_helpers import Receiver, drain, make_worker

ROOT = Path(__file__).resolve().parents[1]


def sample(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


def scrape(client: TestClient) -> dict[tuple[str, tuple[tuple[str, str], ...]], float]:
    r = client.get("/metrics")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    return {
        (s.name, tuple(sorted(s.labels.items()))): s.value
        for fam in text_string_to_metric_families(r.text)
        for s in fam.samples
    }


class _Conflict(Exception):
    sqlstate = "40001"


def serialization_failure() -> OperationalError:
    return OperationalError("UPDATE accounts ...", {}, _Conflict("could not serialize"))


# -------------------------------------------------------------- commit-time counters


def test_counter_applies_only_after_commit(db: Database) -> None:
    before = sample("ledger_events_total", type="test.commit")

    def tx(s: Session) -> None:
        metrics.count(s, metrics.EVENTS, type="test.commit")
        assert sample("ledger_events_total", type="test.commit") == before  # not yet

    db.transact(tx)
    assert sample("ledger_events_total", type="test.commit") == before + 1


def test_counter_is_dropped_on_rollback(db: Database) -> None:
    before = sample("ledger_events_total", type="test.rollback")

    def tx(s: Session) -> None:
        metrics.count(s, metrics.EVENTS, type="test.rollback")
        raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        db.transact(tx)
    # The next transaction on a fresh session must not inherit the dropped callback.
    db.transact(lambda s: s.execute(text("SELECT 1")))
    assert sample("ledger_events_total", type="test.rollback") == before


def test_retried_transaction_counts_once_and_counts_the_retry(db: Database) -> None:
    before = sample("ledger_events_total", type="test.retry")
    retries = sample("ledger_tx_retries_total", sqlstate="40001")
    calls = 0

    def tx(s: Session) -> None:
        nonlocal calls
        calls += 1
        metrics.count(s, metrics.EVENTS, type="test.retry")
        if calls == 1:
            raise serialization_failure()

    db.transact(tx)
    assert calls == 2
    assert sample("ledger_events_total", type="test.retry") == before + 1
    assert sample("ledger_tx_retries_total", sqlstate="40001") == retries + 1


def test_exhausted_retries_are_counted(db: Database) -> None:
    before = sample("ledger_tx_retries_exhausted_total", sqlstate="40001")

    def tx(_: Session) -> None:
        raise serialization_failure()

    with pytest.raises(OperationalError):
        db.transact(tx, retries=1)
    assert sample("ledger_tx_retries_exhausted_total", sqlstate="40001") == before + 1


def test_entries_volume_and_events(db: Database, factory: Factory) -> None:
    cash = factory.account("cash", type=AccountType.ASSET, currency="EUR")
    wallet = factory.account("wallet", currency="EUR")
    posted = sample("ledger_entries_total", kind="posted")
    reversals = sample("ledger_entries_total", kind="reversal")
    volume = sample("ledger_volume_minor_units_total", currency="EUR")
    events = sample("ledger_events_total", type="entry.posted")

    entry = db.transact(
        lambda s: svc.post_entry(
            s,
            postings=[
                PostingSpec(cash.id, Direction.DEBIT, 700, "EUR"),
                PostingSpec(cash.id, Direction.DEBIT, 300, "EUR"),
                PostingSpec(wallet.id, Direction.CREDIT, 1000, "EUR"),
            ],
        )
    )
    db.transact(lambda s: svc.reverse_entry(s, entry.id))

    assert sample("ledger_entries_total", kind="posted") == posted + 1
    assert sample("ledger_entries_total", kind="reversal") == reversals + 1
    assert sample("ledger_volume_minor_units_total", currency="EUR") == volume + 2000
    assert sample("ledger_events_total", type="entry.posted") == events + 1


def test_rejected_entry_is_not_counted(db: Database, factory: Factory) -> None:
    a = factory.account("a")
    b = factory.account("b")
    posted = sample("ledger_entries_total", kind="posted")
    with pytest.raises(Exception, match="balance"):
        db.transact(lambda s: svc.transfer(s, source_id=a.id, destination_id=b.id, amount=5))
    assert sample("ledger_entries_total", kind="posted") == posted


# ----------------------------------------------------------------------------- HTTP


def test_requests_are_labelled_by_route_template(client: TestClient) -> None:
    r = client.post(
        "/v1/accounts", json={"code": "m:1", "name": "m", "type": "asset", "currency": "USD"}
    )
    account_id = r.json()["id"]
    route = "/v1/accounts/{account_id}"
    before = sample("ledger_http_requests_total", method="GET", route=route, status="200")
    missing = sample("ledger_http_requests_total", method="GET", route=route, status="404")
    client.get(f"/v1/accounts/{account_id}")
    client.get(f"/v1/accounts/{uuid.uuid4()}")

    assert sample("ledger_http_requests_total", method="GET", route=route, status="200") == (
        before + 1
    )
    assert sample("ledger_http_requests_total", method="GET", route=route, status="404") == (
        missing + 1
    )
    assert sample("ledger_http_request_duration_seconds_count", method="GET", route=route) >= 2


def test_unknown_paths_share_one_label_and_metrics_is_not_counted(client: TestClient) -> None:
    unmatched = sample("ledger_http_requests_total", method="GET", route="unmatched", status="404")
    client.get(f"/no/such/{uuid.uuid4()}")
    client.get("/metrics")
    assert (
        sample("ledger_http_requests_total", method="GET", route="unmatched", status="404")
        == unmatched + 1
    )
    assert sample("ledger_http_requests_total", method="GET", route="/metrics", status="200") == 0


def test_unhandled_exception_is_counted_as_500(settings: Settings, db: Database) -> None:
    app = create_app(settings, db)

    @app.get("/explode")
    def explode() -> None:
        raise RuntimeError("bug")

    before = sample("ledger_http_requests_total", method="GET", route="/explode", status="500")
    with TestClient(app, raise_server_exceptions=False) as c:
        assert c.get("/explode").status_code == 500
    assert sample("ledger_http_requests_total", method="GET", route="/explode", status="500") == (
        before + 1
    )


def test_metrics_can_be_disabled(settings: Settings, db: Database) -> None:
    app = create_app(settings.model_copy(update={"metrics_enabled": False}), db)
    with TestClient(app) as c:
        assert c.get("/metrics").status_code == 404


def test_idempotent_replay_is_counted(client: TestClient) -> None:
    before = sample("ledger_idempotent_replays_total", scope="POST /v1/accounts")
    body = {"code": "idem:1", "name": "x", "type": "asset", "currency": "USD"}
    headers = {"Idempotency-Key": uuid.uuid4().hex}
    first = client.post("/v1/accounts", json=body, headers=headers)
    second = client.post("/v1/accounts", json=body, headers=headers)
    assert first.status_code == second.status_code == 201
    assert second.headers["Idempotent-Replayed"] == "true"
    assert sample("ledger_idempotent_replays_total", scope="POST /v1/accounts") == before + 1


def test_replay_scope_label_has_no_ids(client: TestClient) -> None:
    cash = client.post(
        "/v1/accounts", json={"code": "c", "name": "c", "type": "asset", "currency": "USD"}
    ).json()["id"]
    wallet = client.post(
        "/v1/accounts", json={"code": "w", "name": "w", "type": "liability", "currency": "USD"}
    ).json()["id"]
    entry = client.post(
        "/v1/entries",
        headers={"Idempotency-Key": uuid.uuid4().hex},
        json={
            "postings": [
                {"account_id": cash, "direction": "debit", "amount": 5, "currency": "USD"},
                {"account_id": wallet, "direction": "credit", "amount": 5, "currency": "USD"},
            ]
        },
    ).json()["id"]
    scope = "POST /v1/entries/{id}/reverse"
    before = sample("ledger_idempotent_replays_total", scope=scope)
    headers = {"Idempotency-Key": uuid.uuid4().hex}
    for _ in range(2):
        assert client.post(f"/v1/entries/{entry}/reverse", headers=headers).status_code == 201
    assert sample("ledger_idempotent_replays_total", scope=scope) == before + 1


# ------------------------------------------------------------------ scrape-time state


def test_scrape_reports_webhook_queue_state(
    client: TestClient, db: Database, factory: Factory
) -> None:
    empty = scrape(client)
    assert empty[("ledger_state_scrape_success", ())] == 1
    assert empty[("ledger_webhook_pending_deliveries", ())] == 0
    assert empty[("ledger_webhook_oldest_pending_age_seconds", ())] == 0
    assert empty[("ledger_webhook_delivery_lag_seconds", ())] == 0

    db.transact(lambda s: wh.create_endpoint(s, url="https://h.example/x", allow_http=False))
    off = db.transact(lambda s: wh.create_endpoint(s, url="https://h.example/y", allow_http=False))
    db.transact(lambda s: wh.disable_endpoint(s, wh.get_endpoint(s, off.id), "test"))
    factory.account("a")  # account.created -> one delivery to the enabled endpoint
    with db.engine.begin() as c:
        c.execute(
            text(
                "UPDATE webhook_deliveries SET created_at = now() - interval '90 seconds', "
                "next_attempt_at = now() - interval '30 seconds'"
            )
        )

    m = scrape(client)
    assert m[("ledger_webhook_pending_deliveries", ())] == 1
    assert m[("ledger_webhook_due_deliveries", ())] == 1
    assert 89 <= m[("ledger_webhook_oldest_pending_age_seconds", ())] < 120
    assert 29 <= m[("ledger_webhook_delivery_lag_seconds", ())] < 60
    assert m[("ledger_webhook_endpoints", (("enabled", "true"),))] == 1
    assert m[("ledger_webhook_endpoints", (("enabled", "false"),))] == 1


def test_scrape_survives_an_unreachable_database(settings: Settings) -> None:
    broken = Database(
        settings.model_copy(
            update={"database_url": "postgresql+psycopg://x:x@127.0.0.1:1/x?connect_timeout=1"}
        )
    )
    try:
        body, _ = metrics.render(broken)
    finally:
        broken.dispose()
    families = {f.name: f for f in text_string_to_metric_families(body.decode())}
    assert families["ledger_state_scrape_success"].samples[0].value == 0
    assert "ledger_webhook_pending_deliveries" not in families


# --------------------------------------------------------------------------- worker


def test_worker_outcomes(db: Database, settings: Settings, factory: Factory) -> None:
    def outcome(name: str) -> float:
        return sample("ledger_webhook_attempts_total", outcome=name)

    def settled(status: str, reason: str) -> float:
        return sample("ledger_webhook_deliveries_settled_total", status=status, reason=reason)

    ok, http_err, net_err = outcome("success"), outcome("http_error"), outcome("network_error")
    delivered = settled("succeeded", "delivered")
    exhausted = settled("dead", "attempts_exhausted")
    gone = settled("dead", "gone")
    disabled = settled("dead", "endpoint_disabled")
    latency = sample("ledger_webhook_attempt_duration_seconds_count")

    calls = {"n": 0}

    def responder(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path == "/flaky":  # network error, then 500, then success
            calls["n"] += 1
            if calls["n"] == 1:
                raise httpx.ConnectError("refused", request=req)
            return httpx.Response(500 if calls["n"] == 2 else 200)
        if path == "/broken":
            return httpx.Response(500)
        return httpx.Response(410)

    # Deliveries take max_attempts (8 by default) from the settings in force at emit time.
    for path in ("flaky", "broken", "gone"):
        db.transact(
            lambda s, p=path: wh.create_endpoint(s, url=f"https://h.example/{p}", allow_http=False)
        )
    factory.account("a")
    worker = make_worker(db, settings, Receiver(responder))
    try:
        drain(worker, db)
    finally:
        worker.close()

    assert outcome("success") == ok + 1
    assert outcome("network_error") == net_err + 1
    # flaky 500 once, broken 500 eight times, gone 410 once
    assert outcome("http_error") == http_err + 10
    assert settled("succeeded", "delivered") == delivered + 1
    assert settled("dead", "attempts_exhausted") == exhausted + 1
    assert settled("dead", "gone") == gone + 1
    assert settled("dead", "endpoint_disabled") == disabled
    assert sample("ledger_webhook_attempt_duration_seconds_count") == latency + 12


def test_deliveries_for_disabled_endpoints_are_counted(
    db: Database, settings: Settings, factory: Factory
) -> None:
    before = sample(
        "ledger_webhook_deliveries_settled_total", status="dead", reason="endpoint_disabled"
    )
    e = db.transact(lambda s: wh.create_endpoint(s, url="https://h.example/z", allow_http=False))
    factory.account("a")
    # Disable behind the API's back so the queued delivery is still pending.
    with db.engine.begin() as c:
        c.execute(text("UPDATE webhook_endpoints SET enabled = false WHERE id = :id"), {"id": e.id})
    worker = make_worker(db, settings, Receiver())
    try:
        drain(worker, db)
    finally:
        worker.close()
    after = sample(
        "ledger_webhook_deliveries_settled_total", status="dead", reason="endpoint_disabled"
    )
    assert after == before + 1


def test_worker_loop_records_poll_time_and_errors(db: Database, settings: Settings) -> None:
    worker = make_worker(db, settings, Receiver())
    errors = sample("ledger_webhook_worker_errors_total")
    stop = threading.Event()

    def failing_run_once() -> list[None]:
        stop.set()
        raise RuntimeError("db down")

    worker.run_once = failing_run_once  # type: ignore[method-assign]
    try:
        worker.run_forever(stop)
    finally:
        worker.close()
    assert sample("ledger_webhook_worker_errors_total") == errors + 1
    assert sample("ledger_webhook_worker_last_poll_timestamp_seconds") > 0


# --------------------------------------------------------------------- reconciliation


def test_reconciliation_counters(db: Database, factory: Factory) -> None:
    from ledger.reconciliation import service as rec

    cash = factory.account("cash", type=AccountType.ASSET, allow_negative=True)
    other = factory.account("equity", type=AccountType.EQUITY, allow_negative=True)
    db.transact(
        lambda s: svc.post_entry(
            s,
            postings=[
                PostingSpec(cash.id, Direction.DEBIT, 1000, "USD"),
                PostingSpec(other.id, Direction.CREDIT, 1000, "USD"),
            ],
            external_ref="r1",
        )
    )
    exceptions = sample("ledger_reconciliations_total", status="exceptions")
    matched = sample("ledger_reconciliation_items_total", kind="matched")
    only = sample("ledger_reconciliation_items_total", kind="statement_only")
    today = dt.date.today().isoformat()
    csv = f"date,amount,reference\n{today},10.00,r1\n{today},-2.50,fee\n".encode()
    db.transact(lambda s: rec.reconcile_csv(s, cash.id, csv))
    assert sample("ledger_reconciliations_total", status="exceptions") == exceptions + 1
    assert sample("ledger_reconciliation_items_total", kind="matched") == matched + 1
    assert sample("ledger_reconciliation_items_total", kind="statement_only") == only + 1


# ------------------------------------------------------------------- multiprocess


def test_multiprocess_counters_are_merged(tmp_path: Path) -> None:
    """Two processes count separately; a third renders the sum, as uvicorn workers do."""
    env = {**os.environ, metrics.MULTIPROC_ENV: str(tmp_path)}
    bump = textwrap.dedent(
        """
        from ledger import metrics
        metrics.HTTP_REQUESTS.labels("GET", "/v1/accounts", "200").inc(3)
        metrics.ENTRIES.labels("posted").inc()
        """
    )
    for _ in range(2):
        subprocess.run([sys.executable, "-c", bump], env=env, check=True, cwd=ROOT)
    show = "from ledger import metrics; print(metrics.render()[0].decode())"
    out = subprocess.run(
        [sys.executable, "-c", show], env=env, check=True, cwd=ROOT, capture_output=True, text=True
    ).stdout
    values = {
        (s.name, tuple(sorted(s.labels.items()))): s.value
        for fam in text_string_to_metric_families(out)
        for s in fam.samples
    }
    key = (
        "ledger_http_requests_total",
        (("method", "GET"), ("route", "/v1/accounts"), ("status", "200")),
    )
    assert values[key] == 6
    assert values[("ledger_entries_total", (("kind", "posted"),))] == 2


def test_prepare_multiprocess_dir_clears_stale_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(metrics.MULTIPROC_ENV, raising=False)
    (tmp_path / "counter_123.db").write_bytes(b"stale")
    (tmp_path / "keep.txt").write_text("x")
    metrics.prepare_multiprocess_dir(str(tmp_path))
    assert os.environ[metrics.MULTIPROC_ENV] == str(tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["keep.txt"]
