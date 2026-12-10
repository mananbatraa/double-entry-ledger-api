"""Worker fairness: a per-endpoint share of every batch, and a per-endpoint circuit
breaker that holds a failing receiver's deliveries instead of spending attempts on them.
"""

from __future__ import annotations

import threading
import uuid
from collections import Counter

import httpx
import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY
from sqlalchemy import select, text

from ledger.config import Settings
from ledger.db import Database
from ledger.domain import DeliveryStatus
from ledger.models import WebhookDelivery, WebhookEndpoint
from ledger.webhooks import service as wh
from ledger.webhooks.worker import Claim, Outcome, circuit_cooldown, claim, record_batch
from tests.webhook_helpers import Receiver, make_all_due, make_worker

OK = Outcome(204, None, "", 1)
DOWN = Outcome(503, "HTTP 503", "", 1)


@pytest.fixture
def fsettings(settings: Settings) -> Settings:
    return settings.model_copy(
        update={
            "webhook_batch_size": 10,
            "webhook_max_per_endpoint": 4,
            "webhook_circuit_failure_threshold": 3,
            "webhook_circuit_cooldown_seconds": 30.0,
            "webhook_circuit_cooldown_max_seconds": 100.0,
        }
    )


def endpoint(db: Database, name: str) -> uuid.UUID:
    url = f"https://{name}.example/hook"
    return db.transact(lambda s: wh.create_endpoint(s, url=url, allow_http=False)).id


def queue(db: Database, endpoint_id: uuid.UUID, n: int, *, age_seconds: int = 0) -> None:
    """Queue ``n`` events for one endpoint, due ``age_seconds`` ago."""

    def tx(s: object) -> None:
        for i in range(n):
            wh.emit(s, "ping", {"n": i}, only_endpoint=endpoint_id)  # type: ignore[arg-type]

    db.transact(tx)  # type: ignore[arg-type]
    with db.engine.begin() as c:
        c.execute(
            text(
                "UPDATE webhook_deliveries SET next_attempt_at = now() - make_interval(secs => :a)"
                " WHERE endpoint_id = :e AND attempts = 0"
            ),
            {"a": age_seconds, "e": endpoint_id},
        )


def get(db: Database, endpoint_id: uuid.UUID) -> WebhookEndpoint:
    with db.session() as s:
        e = s.get(WebhookEndpoint, endpoint_id)
        assert e is not None
        return e


def attempts_by_endpoint(db: Database) -> Counter[uuid.UUID]:
    with db.session() as s:
        rows = s.execute(select(WebhookDelivery.endpoint_id, WebhookDelivery.attempts)).all()
    out: Counter[uuid.UUID] = Counter()
    for e, n in rows:
        out[e] += n
    return out


def fail_all(db: Database, settings: Settings, claims: list[Claim]) -> None:
    record_batch(db, settings, [(c, DOWN) for c in claims])


def seconds_until_open_ends(db: Database, endpoint_id: uuid.UUID) -> float:
    with db.engine.connect() as c:
        v = c.execute(
            text(
                "SELECT extract(epoch FROM circuit_open_until - now()) "
                "FROM webhook_endpoints WHERE id = :e"
            ),
            {"e": endpoint_id},
        ).scalar_one()
    return float(v)


def end_cooldown(db: Database) -> None:
    with db.engine.begin() as c:
        c.execute(
            text(
                "UPDATE webhook_endpoints SET circuit_open_until = now() - interval '1 second' "
                "WHERE circuit_open_until IS NOT NULL"
            )
        )


# ----------------------------------------------------------------------- fair share


def test_batch_gives_each_endpoint_at_most_its_share(db: Database, fsettings: Settings) -> None:
    busy, quiet = endpoint(db, "busy"), endpoint(db, "quiet")
    queue(db, busy, 30)
    queue(db, quiet, 3)
    got = Counter(c.endpoint_id for c in claim(db, fsettings))
    assert got == {busy: 4, quiet: 3}


def test_old_backlog_does_not_starve_a_new_event(db: Database, fsettings: Settings) -> None:
    """Before the share, a failing endpoint's 50 overdue retries sorted ahead of a
    healthy endpoint's fresh event and filled five whole batches."""
    broken, healthy = endpoint(db, "broken"), endpoint(db, "healthy")
    queue(db, broken, 50, age_seconds=600)
    queue(db, healthy, 1)
    got = Counter(c.endpoint_id for c in claim(db, fsettings))
    assert got[healthy] == 1
    assert got[broken] == 4


def test_share_keeps_due_order_within_an_endpoint(db: Database, fsettings: Settings) -> None:
    e = endpoint(db, "ordered")
    queue(db, e, 6)
    with db.session() as s:
        expected = list(
            s.scalars(
                select(WebhookDelivery.id)
                .where(WebhookDelivery.endpoint_id == e)
                .order_by(
                    WebhookDelivery.next_attempt_at, WebhookDelivery.created_at, WebhookDelivery.id
                )
            )
        )
    first = [c.delivery_id for c in claim(db, fsettings)]
    second = [c.delivery_id for c in claim(db, fsettings)]
    assert first + second == expected


def test_full_batch_is_still_used_when_one_endpoint_has_everything(
    db: Database, fsettings: Settings
) -> None:
    e = endpoint(db, "only")
    queue(db, e, 20)
    assert len(claim(db, fsettings)) == 4  # the share caps it; the next poll takes more
    assert len(claim(db, fsettings.model_copy(update={"webhook_max_per_endpoint": 50}))) == 10


# ------------------------------------------------------------------- circuit breaker


def test_cooldown_doubles_per_failed_probe_and_is_capped() -> None:
    assert [circuit_cooldown(k, base=30, cap=100) for k in range(1, 5)] == [30, 60, 100, 100]
    assert circuit_cooldown(10_000, base=30, cap=900) == 900  # no float overflow


def test_circuit_opens_after_threshold_and_holds_deliveries(
    db: Database, fsettings: Settings, client: TestClient
) -> None:
    e = endpoint(db, "down")
    queue(db, e, 8)
    fail_all(db, fsettings, claim(db, fsettings))  # 4 failures >= threshold 3
    ep = get(db, e)
    assert ep.consecutive_failures == 4
    assert ep.circuit_open_until is not None
    assert 25 < seconds_until_open_ends(db, e) <= 30

    with db.engine.begin() as c:  # backoff over, but the circuit is still open
        c.execute(text("UPDATE webhook_deliveries SET next_attempt_at = now()"))
    assert claim(db, fsettings) == []
    assert sum(attempts_by_endpoint(db).values()) == 4  # held rows spent nothing

    body = client.get(f"/v1/webhook-endpoints/{e}").json()
    assert body["circuit"]["state"] == "open"
    assert body["circuit"]["consecutive_failures"] == 4


def test_half_open_sends_one_probe_and_a_failed_probe_doubles_the_wait(
    db: Database, fsettings: Settings, client: TestClient
) -> None:
    e = endpoint(db, "flapping")
    queue(db, e, 8)
    fail_all(db, fsettings, claim(db, fsettings))
    make_all_due(db)  # cooldown over: half-open

    assert client.get(f"/v1/webhook-endpoints/{e}").json()["circuit"]["state"] == "half_open"
    (probe,) = claim(db, fsettings)
    assert probe.probe
    assert claim(db, fsettings) == []  # nobody else probes while it is in flight

    fail_all(db, fsettings, [probe])
    assert get(db, e).consecutive_failures == 5
    assert 55 < seconds_until_open_ends(db, e) <= 60  # 30 s * 2 for the first failed probe


def test_successful_probe_closes_the_circuit_and_the_backlog_flows(
    db: Database, fsettings: Settings
) -> None:
    e = endpoint(db, "recovered")
    queue(db, e, 8)
    fail_all(db, fsettings, claim(db, fsettings))
    make_all_due(db)
    (probe,) = claim(db, fsettings)
    closed = sample_transitions("closed")
    assert record_batch(db, fsettings, [(probe, OK)]) == [DeliveryStatus.SUCCEEDED]
    assert sample_transitions("closed") == closed + 1
    ep = get(db, e)
    assert ep.circuit_open_until is None
    assert ep.consecutive_failures == 0
    make_all_due(db)
    assert len(claim(db, fsettings)) == 4  # full share again


def test_success_in_a_mixed_batch_resets_the_count(db: Database, fsettings: Settings) -> None:
    e = endpoint(db, "mixed")
    queue(db, e, 4)
    c1, c2, c3, c4 = claim(db, fsettings)
    record_batch(db, fsettings, [(c1, DOWN), (c2, DOWN), (c3, OK), (c4, DOWN)])
    assert get(db, e).consecutive_failures == 0
    assert get(db, e).circuit_open_until is None


def test_failures_accumulate_across_batches(db: Database, fsettings: Settings) -> None:
    e = endpoint(db, "slowly-failing")
    queue(db, e, 3)
    for _ in range(2):
        c = claim(db, fsettings.model_copy(update={"webhook_max_per_endpoint": 1}))
        fail_all(db, fsettings, c)
    assert get(db, e).circuit_open_until is None
    assert get(db, e).consecutive_failures == 2
    fail_all(db, fsettings, claim(db, fsettings))
    assert get(db, e).circuit_open_until is not None


def test_stragglers_after_the_trip_do_not_extend_the_cooldown(
    db: Database, fsettings: Settings
) -> None:
    """Two workers had attempts in flight when the endpoint died; the second worker's
    results arrive after the first one tripped the circuit."""
    e = endpoint(db, "stragglers")
    queue(db, e, 8)
    one = claim(db, fsettings.model_copy(update={"webhook_max_per_endpoint": 3}))
    two = claim(db, fsettings.model_copy(update={"webhook_max_per_endpoint": 3}))
    opened = sample_transitions("open")
    fail_all(db, fsettings, one)
    before = seconds_until_open_ends(db, e)
    fail_all(db, fsettings, two)
    assert get(db, e).consecutive_failures == 6
    assert seconds_until_open_ends(db, e) <= before
    assert sample_transitions("open") == opened + 1


def test_threshold_zero_turns_the_breaker_off(db: Database, fsettings: Settings) -> None:
    off = fsettings.model_copy(update={"webhook_circuit_failure_threshold": 0})
    e = endpoint(db, "always-tried")
    queue(db, e, 8)
    fail_all(db, off, claim(db, off))
    assert get(db, e).circuit_open_until is None
    make_all_due(db)
    assert len(claim(db, off)) == 4


def test_only_one_probe_across_competing_workers(db: Database, fsettings: Settings) -> None:
    e = endpoint(db, "contended")
    queue(db, e, 10)
    fail_all(db, fsettings, claim(db, fsettings))
    make_all_due(db)
    barrier = threading.Barrier(6)
    results: list[list[Claim]] = []
    lock = threading.Lock()

    def run() -> None:
        barrier.wait()
        got = claim(db, fsettings)
        with lock:
            results.append(got)

    threads = [threading.Thread(target=run) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(len(r) for r in results) == 1


def test_gone_probe_disables_the_endpoint(db: Database, fsettings: Settings) -> None:
    e = endpoint(db, "gone")
    queue(db, e, 6)
    fail_all(db, fsettings, claim(db, fsettings))
    make_all_due(db)
    (probe,) = claim(db, fsettings)
    record_batch(db, fsettings, [(probe, Outcome(410, "HTTP 410", "", 1))])
    ep = get(db, e)
    assert not ep.enabled
    with db.session() as s:
        statuses = set(
            s.scalars(select(WebhookDelivery.status).where(WebhookDelivery.endpoint_id == e))
        )
    assert statuses == {DeliveryStatus.DEAD}


# ---------------------------------------------------------------- operator controls


def test_reset_circuit_releases_held_deliveries(
    db: Database, fsettings: Settings, client: TestClient
) -> None:
    e = endpoint(db, "fixed")
    queue(db, e, 8)
    fail_all(db, fsettings, claim(db, fsettings))
    with db.engine.begin() as c:
        c.execute(text("UPDATE webhook_deliveries SET next_attempt_at = now()"))
    assert claim(db, fsettings) == []

    r = client.post(f"/v1/webhook-endpoints/{e}/reset-circuit")
    assert r.status_code == 200
    assert r.json()["circuit"] == {"state": "closed", "consecutive_failures": 0, "open_until": None}
    assert len(claim(db, fsettings)) == 4
    assert client.post(f"/v1/webhook-endpoints/{uuid.uuid4()}/reset-circuit").status_code == 404


def test_new_url_or_reenabling_closes_the_circuit(
    db: Database, fsettings: Settings, client: TestClient
) -> None:
    e = endpoint(db, "moving")
    queue(db, e, 4)
    fail_all(db, fsettings, claim(db, fsettings))
    assert get(db, e).circuit_open_until is not None
    r = client.patch(f"/v1/webhook-endpoints/{e}", json={"url": "https://moved.example/hook"})
    assert r.json()["circuit"]["state"] == "closed"

    queue(db, e, 4)
    fail_all(db, fsettings, claim(db, fsettings))
    client.patch(f"/v1/webhook-endpoints/{e}", json={"enabled": False})
    r = client.patch(f"/v1/webhook-endpoints/{e}", json={"enabled": True})
    assert r.json()["circuit"]["state"] == "closed"
    assert r.json()["circuit"]["consecutive_failures"] == 0


# -------------------------------------------------------------------- end to end


def test_worker_keeps_delivering_to_healthy_endpoints_while_one_is_down(
    db: Database, fsettings: Settings
) -> None:
    down, up = endpoint(db, "down"), endpoint(db, "up")
    queue(db, down, 40, age_seconds=300)
    queue(db, up, 12)
    rx = Receiver(lambda r: httpx.Response(503 if r.url.host == "down.example" else 204))
    worker = make_worker(db, fsettings, rx)
    try:
        for _ in range(3):  # 3 polls of 10: the healthy endpoint's 12 all go out
            worker.run_once()
    finally:
        worker.close()
    hosts = Counter(r.url.host for r in rx.requests)
    assert hosts["up.example"] == 12
    # The down endpoint tripped after its first share; nothing more was spent on it.
    assert hosts["down.example"] == 4
    assert get(db, down).circuit_open_until is not None


# ------------------------------------------------------------------------- metrics


def sample_transitions(to: str) -> float:
    return REGISTRY.get_sample_value("ledger_webhook_circuit_transitions_total", {"to": to}) or 0


def test_metrics_count_transitions_and_held_deliveries(
    db: Database, fsettings: Settings, client: TestClient
) -> None:
    opened, closed = sample_transitions("open"), sample_transitions("closed")
    down, up = endpoint(db, "down"), endpoint(db, "up")
    queue(db, down, 6)
    fail_all(db, fsettings, claim(db, fsettings.model_copy(update={"webhook_batch_size": 4})))
    queue(db, up, 2, age_seconds=60)
    with db.engine.begin() as c:
        c.execute(
            text("UPDATE webhook_deliveries SET next_attempt_at = now() WHERE endpoint_id = :e"),
            {"e": down},
        )

    lines = {
        line.split(" ")[0]: float(line.split(" ")[1])
        for line in client.get("/metrics").text.splitlines()
        if line.startswith("ledger_webhook_") and "{" not in line.split(" ")[0]
    }
    assert lines["ledger_webhook_held_deliveries"] == 6
    assert lines["ledger_webhook_due_deliveries"] == 2
    assert lines["ledger_webhook_open_circuits"] == 1
    assert 55 <= lines["ledger_webhook_delivery_lag_seconds"] < 120  # the held rows don't count
    assert sample_transitions("open") == opened + 1

    client.post(f"/v1/webhook-endpoints/{down}/reset-circuit")
    assert sample_transitions("closed") == closed  # a manual reset is not a recovery
    make_all_due(db)
    claims = claim(db, fsettings)
    record_batch(db, fsettings, [(c, OK) for c in claims])
    assert sample_transitions("closed") == closed  # the circuit was already closed
