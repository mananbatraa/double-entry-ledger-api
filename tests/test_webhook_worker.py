"""Delivery worker: signed requests, retries with backoff, dead-lettering, 410 handling,
leases and fencing, and exactly-one send per delivery across competing workers."""

from __future__ import annotations

import json
import threading
import uuid

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from ledger.config import Settings
from ledger.db import Database
from ledger.domain import DeliveryStatus
from ledger.models import WebhookAttempt, WebhookDelivery
from ledger.webhooks import service as wh
from ledger.webhooks.signing import SIGNATURE_HEADER, verify
from ledger.webhooks.worker import Outcome, backoff, claim, record
from tests.conftest import Factory
from tests.webhook_helpers import Receiver, drain, make_all_due, make_worker

URL = "https://hooks.example/ledger"


@pytest.fixture
def wsettings(settings: Settings) -> Settings:
    return settings.model_copy(update={"webhook_batch_size": 5, "webhook_lease_seconds": 30})


def add_endpoint(db: Database, *types: str) -> tuple[uuid.UUID, str]:
    e = db.transact(lambda s: wh.create_endpoint(s, url=URL, allow_http=False, event_types=types))
    return e.id, e.secret


def deliveries(db: Database) -> list[WebhookDelivery]:
    with db.session() as s:
        return list(s.scalars(select(WebhookDelivery)).unique())


def attempts(db: Database, delivery_id: uuid.UUID) -> list[WebhookAttempt]:
    with db.session() as s:
        return list(
            s.scalars(
                select(WebhookAttempt)
                .where(WebhookAttempt.delivery_id == delivery_id)
                .order_by(WebhookAttempt.attempt)
            )
        )


# --------------------------------------------------------------------------- backoff


def test_backoff_grows_exponentially_with_bounded_jitter() -> None:
    lo = [backoff(n, base=5, cap=3600, rand=lambda: 0.0) for n in range(1, 6)]
    hi = [backoff(n, base=5, cap=3600, rand=lambda: 1.0) for n in range(1, 6)]
    assert lo == [2.5, 5, 10, 20, 40]
    assert hi == [5, 10, 20, 40, 80]
    assert backoff(30, base=5, cap=3600, rand=lambda: 1.0) == 3600
    assert backoff(30, base=5, cap=3600, rand=lambda: 0.0) == 1800


# --------------------------------------------------------------------------- happy path


def test_delivers_signed_event_with_headers(
    db: Database, wsettings: Settings, factory: Factory
) -> None:
    _, secret = add_endpoint(db)
    acct = factory.account("alice")
    rx = Receiver()
    worker = make_worker(db, wsettings, rx)
    assert worker.run_once() == [DeliveryStatus.SUCCEEDED]

    (req,) = rx.requests
    assert verify(secret, req.headers[SIGNATURE_HEADER], req.content) > 0
    body = json.loads(req.content)
    assert body["type"] == "account.created"
    assert body["data"]["id"] == str(acct.id)
    assert body["data"]["code"] == "alice"
    assert req.headers["Ledger-Event-Id"] == body["id"]
    assert req.headers["Ledger-Event-Type"] == "account.created"
    assert req.headers["Ledger-Delivery-Attempt"] == "1"
    assert req.headers["content-type"] == "application/json"
    assert req.headers["user-agent"].startswith("ledger-webhooks/")

    (d,) = deliveries(db)
    assert d.status is DeliveryStatus.SUCCEEDED
    assert d.delivered_at is not None
    assert d.last_status_code == 200
    (a,) = attempts(db, d.id)
    assert (a.attempt, a.status_code, a.response_body) == (1, 200, "ok")
    assert worker.run_once() == []  # nothing left


def test_not_yet_due_deliveries_are_not_claimed(
    db: Database, wsettings: Settings, factory: Factory
) -> None:
    add_endpoint(db)
    factory.account()
    with db.engine.begin() as c:
        c.execute(text("UPDATE webhook_deliveries SET next_attempt_at = now() + interval '1h'"))
    assert claim(db, wsettings) == []


# --------------------------------------------------------------------------- failures


def test_retries_with_backoff_then_succeeds(
    db: Database, wsettings: Settings, factory: Factory
) -> None:
    add_endpoint(db)
    factory.account()
    answers = iter([500, 502])
    rx = Receiver(lambda _: httpx.Response(next(answers, 200)))
    worker = make_worker(db, wsettings, rx)

    assert worker.run_once() == [DeliveryStatus.PENDING]
    (d,) = deliveries(db)
    assert d.attempts == 1
    assert d.last_error == "HTTP 500"
    with db.session() as s:
        wait = s.scalar(
            text(
                "SELECT extract(epoch FROM next_attempt_at - now())::float FROM webhook_deliveries"
            )
        )
    lo, hi = wsettings.webhook_backoff_base_seconds / 2, wsettings.webhook_backoff_base_seconds
    assert lo - 1 <= wait <= hi + 1
    assert worker.run_once() == []  # backing off

    drain(worker, db)
    (d,) = deliveries(db)
    assert d.status is DeliveryStatus.SUCCEEDED
    assert [a.status_code for a in attempts(db, d.id)] == [500, 502, 200]
    # Same body bytes and event id on every attempt; attempt header counts up.
    assert len({r.content for r in rx.requests}) == 1
    assert [r.headers["Ledger-Delivery-Attempt"] for r in rx.requests] == ["1", "2", "3"]


def test_gives_up_after_max_attempts_and_redeliver_revives(
    db: Database, wsettings: Settings, factory: Factory, client: TestClient
) -> None:
    add_endpoint(db)
    factory.account()
    down = True
    rx = Receiver(lambda _: httpx.Response(503 if down else 204))
    worker = make_worker(db, wsettings, rx)
    drain(worker, db)
    (d,) = deliveries(db)
    assert d.status is DeliveryStatus.DEAD
    # The budget is fixed when the event is emitted (the API's settings, default 8).
    n = db.settings.webhook_max_attempts
    assert d.attempts == d.max_attempts == n

    body = client.get(f"/v1/webhook-deliveries/{d.id}").json()
    assert body["status"] == "dead"
    assert body["next_attempt_at"] is None
    assert [a["status_code"] for a in body["attempt_log"]] == [503] * n

    down = False
    r = client.post(f"/v1/webhook-deliveries/{d.id}/redeliver", json={"max_attempts": 2})
    assert r.status_code == 202
    assert r.json()["status"] == "pending"
    assert r.json()["max_attempts"] == n + 2
    assert worker.run_once() == [DeliveryStatus.SUCCEEDED]
    assert [a.attempt for a in attempts(db, d.id)] == list(range(1, n + 2))


def test_network_errors_are_retried(db: Database, wsettings: Settings, factory: Factory) -> None:
    add_endpoint(db)
    factory.account()
    calls = 0

    def flaky(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ConnectError("connection refused", request=req)
        if calls == 2:
            raise httpx.ReadTimeout("timed out", request=req)
        return httpx.Response(200)

    worker = make_worker(db, wsettings, Receiver(flaky))
    drain(worker, db)
    (d,) = deliveries(db)
    assert d.status is DeliveryStatus.SUCCEEDED
    errs = [a.error for a in attempts(db, d.id)]
    assert errs[0].startswith("ConnectError")
    assert errs[1].startswith("ReadTimeout")
    assert errs[2] is None


def test_redirects_are_failures_not_followed(
    db: Database, wsettings: Settings, factory: Factory
) -> None:
    add_endpoint(db)
    factory.account()
    rx = Receiver(lambda _: httpx.Response(301, headers={"Location": "https://evil.example/"}))
    worker = make_worker(db, wsettings, rx)
    assert worker.run_once() == [DeliveryStatus.PENDING]
    assert len(rx.requests) == 1
    assert deliveries(db)[0].last_error == "HTTP 301"


def test_retry_after_is_honoured(db: Database, wsettings: Settings, factory: Factory) -> None:
    add_endpoint(db)
    factory.account()
    rx = Receiver(lambda _: httpx.Response(429, headers={"Retry-After": "120"}))
    make_worker(db, wsettings, rx).run_once()
    with db.session() as s:
        wait = s.scalar(
            text(
                "SELECT extract(epoch FROM next_attempt_at - now())::float FROM webhook_deliveries"
            )
        )
    assert 118 <= wait <= 122


def test_gone_disables_endpoint_and_kills_its_queue(
    db: Database, wsettings: Settings, factory: Factory, client: TestClient
) -> None:
    eid, _ = add_endpoint(db)
    other, _ = add_endpoint(db)
    factory.account()
    factory.account()

    def gone_for_eid(req: httpx.Request) -> httpx.Response:
        return httpx.Response(410 if req.headers["Ledger-Delivery-Id"] in mine else 200)

    mine = {str(d.id) for d in deliveries(db) if d.endpoint_id == eid}
    rx = Receiver(gone_for_eid)
    worker = make_worker(db, wsettings.model_copy(update={"webhook_batch_size": 1}), rx)
    drain(worker, db)

    ep = client.get(f"/v1/webhook-endpoints/{eid}").json()
    assert ep["enabled"] is False
    assert ep["disabled_reason"] == "receiver answered 410 Gone"
    by_endpoint = {(d.endpoint_id, d.status) for d in deliveries(db)}
    assert by_endpoint == {(eid, DeliveryStatus.DEAD), (other, DeliveryStatus.SUCCEEDED)}
    # Only one request ever reached the gone endpoint; the second delivery was dropped.
    assert sum(r.headers["Ledger-Delivery-Id"] in mine for r in rx.requests) == 1
    dead = [d for d in deliveries(db) if d.endpoint_id == eid and d.attempts == 0]
    assert dead[0].last_error == "endpoint disabled: receiver answered 410 Gone"
    # Redelivery to a disabled endpoint is refused until it is re-enabled.
    assert client.post(f"/v1/webhook-deliveries/{dead[0].id}/redeliver").status_code == 409


# --------------------------------------------------------------------------- leases


def test_expired_lease_is_reclaimed_and_stale_result_is_fenced(
    db: Database, wsettings: Settings, factory: Factory
) -> None:
    add_endpoint(db)
    factory.account()
    (first,) = claim(db, wsettings)
    assert claim(db, wsettings) == []  # leased: invisible to other workers
    make_all_due(db)  # the first worker "hung" past its lease
    (second,) = claim(db, wsettings)
    assert (first.delivery_id, first.attempt, second.attempt) == (second.delivery_id, 1, 2)

    assert record(db, wsettings, second, Outcome(200, None, "ok", 5)) is DeliveryStatus.SUCCEEDED
    # The hung worker finally gets a 500; it must not undo the success.
    assert record(db, wsettings, first, Outcome(500, "HTTP 500", "", 9000)) is None
    (d,) = deliveries(db)
    assert d.status is DeliveryStatus.SUCCEEDED
    assert d.last_status_code == 200
    assert [(a.attempt, a.status_code) for a in attempts(db, d.id)] == [(1, 500), (2, 200)]


def test_competing_workers_send_each_delivery_once(
    db: Database, wsettings: Settings, factory: Factory
) -> None:
    add_endpoint(db)
    for _ in range(40):
        factory.account()
    rx = Receiver()
    workers = [make_worker(db, wsettings, rx) for _ in range(4)]
    barrier = threading.Barrier(len(workers))

    def run(i: int) -> None:
        barrier.wait()
        while workers[i].run_once():
            pass

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(workers))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    ids = [r.headers["Ledger-Delivery-Id"] for r in rx.requests]
    assert len(ids) == 40
    assert len(set(ids)) == 40
    assert {d.status for d in deliveries(db)} == {DeliveryStatus.SUCCEEDED}


def test_event_order_within_endpoint_follows_commit_order(
    db: Database, wsettings: Settings, factory: Factory
) -> None:
    add_endpoint(db)
    for i in range(6):
        factory.account(f"o:{i}")
    rx = Receiver()
    worker = make_worker(db, wsettings.model_copy(update={"webhook_batch_size": 1}), rx)
    drain(worker, db)
    seqs = [b["seq"] for b in rx.bodies()]
    assert seqs == sorted(seqs)
    assert [b["data"]["code"] for b in rx.bodies()] == [f"o:{i}" for i in range(6)]


def test_rows_for_disabled_endpoints_do_not_stall_the_batch(
    db: Database, wsettings: Settings, factory: Factory
) -> None:
    stale, _ = add_endpoint(db)
    for _ in range(3):
        factory.account()
    # Disabled behind the service's back (e.g. by hand in psql): its rows are still pending.
    with db.engine.begin() as c:
        c.execute(text("UPDATE webhook_endpoints SET enabled = false"))
    add_endpoint(db)
    factory.account()
    worker = make_worker(db, wsettings.model_copy(update={"webhook_batch_size": 1}), Receiver())
    assert worker.run_once() == [DeliveryStatus.SUCCEEDED]
    dead = [d for d in deliveries(db) if d.endpoint_id == stale]
    assert len(dead) == 3
    assert all(d.status is DeliveryStatus.DEAD and d.attempts == 0 for d in dead)
