"""Webhook outbox and management API: events commit atomically with ledger changes,
fan out to subscribed endpoints only, and secrets are handled carefully."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from ledger.api.schemas import AccountOut, EntryOut
from ledger.db import Database
from ledger.domain import AccountType, DeliveryStatus, Direction, PostingSpec
from ledger.errors import InsufficientFunds, ValidationFailed
from ledger.models import WebhookDelivery, WebhookEvent
from ledger.services import ledger as svc
from ledger.webhooks import service as wh
from ledger.webhooks.payloads import account_payload, entry_payload
from tests.conftest import Factory

URL = "https://hooks.example/ledger"


def count(db: Database, model: Any) -> int:
    with db.session() as s:
        return int(s.scalar(select(func.count()).select_from(model)) or 0)


def endpoint(db: Database, *types: str, url: str = URL) -> uuid.UUID:
    return db.transact(
        lambda s: wh.create_endpoint(s, url=url, allow_http=False, event_types=types).id
    )


def fund(factory: Factory, db: Database, amount: int = 1000) -> tuple[Any, Any]:
    cash = factory.account(type=AccountType.ASSET)
    wallet = factory.account()
    db.transact(
        lambda s: svc.post_entry(
            s,
            postings=[
                PostingSpec(cash.id, Direction.DEBIT, amount, "USD"),
                PostingSpec(wallet.id, Direction.CREDIT, amount, "USD"),
            ],
        )
    )
    return cash, wallet


# --------------------------------------------------------------------------- outbox


def test_events_are_recorded_even_without_endpoints(db: Database, factory: Factory) -> None:
    fund(factory, db)
    with db.session() as s:
        types = [e.type for e in wh.list_events(s, limit=10)]
    assert types == ["account.created", "account.created", "entry.posted"]
    assert count(db, WebhookDelivery) == 0


def test_fan_out_respects_subscriptions_and_enabled(db: Database, factory: Factory) -> None:
    every = endpoint(db)
    entries_only = endpoint(db, "entry.posted")
    off = endpoint(db)
    db.transact(lambda s: wh.update_endpoint(s, off, allow_http=False, enabled=False))
    fund(factory, db)
    with db.session() as s:
        got = {(d.endpoint_id, d.event.type) for d in s.scalars(select(WebhookDelivery)).unique()}
    assert got == {
        (every, "account.created"),
        (every, "entry.posted"),
        (entries_only, "entry.posted"),
    }


def test_rolled_back_change_emits_nothing(db: Database, factory: Factory) -> None:
    endpoint(db)
    _, wallet = fund(factory, db, 100)
    other = factory.account()
    before = (count(db, WebhookEvent), count(db, WebhookDelivery))
    with pytest.raises(InsufficientFunds):
        db.transact(
            lambda s: svc.transfer(s, source_id=wallet.id, destination_id=other.id, amount=101)
        )
    assert (count(db, WebhookEvent), count(db, WebhookDelivery)) == before


def test_reversal_emits_entry_reversed(db: Database, factory: Factory) -> None:
    fund(factory, db)
    with db.session() as s:
        original = wh.list_events(s, limit=10, type="entry.posted")[0].payload["id"]
    db.transact(lambda s: svc.reverse_entry(s, uuid.UUID(original)))
    with db.session() as s:
        (ev,) = wh.list_events(s, limit=10, type="entry.reversed")
    assert ev.payload["reverses_entry_id"] == original


def test_payloads_match_api_representations(db: Database, factory: Factory) -> None:
    cash, _ = fund(factory, db)
    with db.session() as s:
        a = svc.get_account(s, cash.id)
        assert account_payload(a) == AccountOut.of(a).model_dump(mode="json")
        e = svc.list_entries(s, limit=1)[0]
        assert entry_payload(e) == EntryOut.of(e).model_dump(mode="json")


def test_events_are_append_only(db: Database, factory: Factory) -> None:
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError

    factory.account()
    with pytest.raises(IntegrityError, match="append-only"), db.engine.begin() as c:
        c.execute(text("UPDATE webhook_events SET type = 'x'"))
    with pytest.raises(IntegrityError, match="append-only"), db.engine.begin() as c:
        c.execute(text("DELETE FROM webhook_events"))


# --------------------------------------------------------------------------- validation


@pytest.mark.parametrize(
    ("url", "allow_http", "message"),
    [
        ("http://hooks.example/x", False, "must use https"),
        ("ftp://hooks.example/x", True, "must use https or http"),
        ("https:///nohost", False, "no host"),
        ("https://user:pw@hooks.example/x", False, "credentials"),
    ],
)
def test_url_validation(url: str, allow_http: bool, message: str) -> None:
    with pytest.raises(ValidationFailed, match=message):
        wh.validate_url(url, allow_http=allow_http)


def test_http_allowed_when_configured() -> None:
    assert wh.validate_url("http://localhost:9000/hook", allow_http=True)


def test_unknown_event_types_rejected() -> None:
    with pytest.raises(ValidationFailed, match=r"entry\.deleted"):
        wh.validate_event_types(["entry.posted", "entry.deleted"])
    with pytest.raises(ValidationFailed, match="ping"):
        wh.validate_event_types(["ping"])  # only sent on request
    assert wh.validate_event_types(["entry.posted", "entry.posted"]) == ["entry.posted"]


def test_rotation_keeps_old_secret_for_grace_period(db: Database) -> None:
    eid = endpoint(db)
    with db.session() as s:
        old = wh.get_endpoint(s, eid).secret
    e = db.transact(lambda s: wh.rotate_secret(s, eid, grace=dt.timedelta(hours=1)))
    assert e.secret != old
    assert wh.active_secrets(e) == [e.secret, old]
    later = dt.datetime.now(dt.UTC) + dt.timedelta(hours=2)
    assert wh.active_secrets(e, later) == [e.secret]
    e2 = db.transact(lambda s: wh.rotate_secret(s, eid, grace=dt.timedelta(0)))
    assert wh.active_secrets(e2) == [e2.secret]


# --------------------------------------------------------------------------- API


def create_endpoint(client: TestClient, **kw: Any) -> dict[str, Any]:
    r = client.post("/v1/webhook-endpoints", json={"url": URL, **kw})
    assert r.status_code == 201, r.text
    return r.json()  # type: ignore[no-any-return]


def test_api_endpoint_lifecycle(client: TestClient) -> None:
    e = create_endpoint(client, description="ops", event_types=["entry.posted"])
    assert e["secret"].startswith("whsec_")
    assert e["event_types"] == ["entry.posted"]
    # The secret is only ever shown on create and rotate.
    got = client.get(f"/v1/webhook-endpoints/{e['id']}").json()
    assert "secret" not in got
    assert all("secret" not in x for x in client.get("/v1/webhook-endpoints").json())

    r = client.patch(f"/v1/webhook-endpoints/{e['id']}", json={"enabled": False})
    assert r.json()["enabled"] is False
    assert r.json()["disabled_reason"] == "disabled by API"
    r = client.patch(f"/v1/webhook-endpoints/{e['id']}", json={"enabled": True, "event_types": []})
    assert r.json()["enabled"] is True
    assert r.json()["disabled_reason"] is None
    assert r.json()["event_types"] == []

    rotated = client.post(f"/v1/webhook-endpoints/{e['id']}/rotate-secret").json()
    assert rotated["secret"] != e["secret"]
    assert rotated["previous_secret_expires_at"] is not None


def test_api_rejects_bad_endpoints(client: TestClient) -> None:
    r = client.post("/v1/webhook-endpoints", json={"url": "http://hooks.example/x"})
    assert r.status_code == 422
    assert r.json()["type"].endswith("validation_failed")
    r = client.post("/v1/webhook-endpoints", json={"url": URL, "event_types": ["nope"]})
    assert r.status_code == 422
    assert "entry.posted" in r.json()["extra"]["allowed"]
    assert client.get(f"/v1/webhook-endpoints/{uuid.uuid4()}").status_code == 404


def test_api_event_log_pagination(client: TestClient) -> None:
    for i in range(5):
        r = client.post(
            "/v1/accounts",
            json={"code": f"ev:{i}", "name": "x", "type": "liability", "currency": "USD"},
        )
        assert r.status_code == 201
    page = client.get("/v1/events", params={"limit": 3}).json()
    assert [e["data"]["code"] for e in page["data"]] == ["ev:0", "ev:1", "ev:2"]
    rest = client.get("/v1/events", params={"limit": 3, "cursor": page["next_cursor"]}).json()
    assert [e["data"]["code"] for e in rest["data"]] == ["ev:3", "ev:4"]
    assert rest["next_cursor"] is None
    one = client.get(f"/v1/events/{rest['data'][0]['id']}").json()
    assert one["type"] == "account.created"
    assert client.get("/v1/events", params={"type": "entry.posted"}).json()["data"] == []


def test_api_ping_queues_a_delivery_for_one_endpoint(client: TestClient) -> None:
    a = create_endpoint(client)
    create_endpoint(client)
    r = client.post(f"/v1/webhook-endpoints/{a['id']}/ping")
    assert r.status_code == 202
    d = r.json()
    assert d["event_type"] == "ping"
    assert d["status"] == "pending"
    assert d["endpoint_id"] == a["id"]
    deliveries = client.get(f"/v1/webhook-endpoints/{a['id']}/deliveries").json()["data"]
    assert [x["id"] for x in deliveries] == [d["id"]]
    client.patch(f"/v1/webhook-endpoints/{a['id']}", json={"enabled": False})
    assert client.post(f"/v1/webhook-endpoints/{a['id']}/ping").status_code == 409


def test_api_lists_deliveries_by_status(client: TestClient, db: Database) -> None:
    e = create_endpoint(client)
    for i in range(3):
        client.post(
            "/v1/accounts",
            json={"code": f"d:{i}", "name": "x", "type": "liability", "currency": "USD"},
        )
    url = f"/v1/webhook-endpoints/{e['id']}/deliveries"
    page = client.get(url, params={"limit": 2}).json()
    assert len(page["data"]) == 2
    assert page["next_cursor"]
    rest = client.get(url, params={"limit": 2, "cursor": page["next_cursor"]}).json()
    assert len(rest["data"]) == 1
    assert len(client.get(url, params={"status": "pending"}).json()["data"]) == 3
    assert client.get(url, params={"status": "dead"}).json()["data"] == []
    assert all(d["status"] == DeliveryStatus.PENDING for d in page["data"])
