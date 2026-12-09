"""Idempotency keys: replays, conflicts and exactly-once under concurrent duplicates."""

from __future__ import annotations

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from fastapi.testclient import TestClient

from ledger import idempotency
from ledger.db import Database
from ledger.errors import IdempotencyKeyReused, ValidationFailed
from ledger.services import ledger as svc
from tests.test_api import create, deposit


@pytest.fixture
def ledger(client: TestClient) -> dict[str, Any]:
    cash = create(client, "cash", "asset")
    alice = create(client, "alice")
    bob = create(client, "bob")
    deposit(client, cash["id"], alice["id"], 1000)
    return {"cash": cash, "alice": alice, "bob": bob}


def transfer_body(ledger: dict[str, Any], amount: int = 10) -> dict[str, Any]:
    return {
        "source_account_id": ledger["alice"]["id"],
        "destination_account_id": ledger["bob"]["id"],
        "amount": amount,
    }


def test_replay_returns_identical_response(client: TestClient, ledger: dict[str, Any]) -> None:
    h = {"Idempotency-Key": "pay-123"}
    first = client.post("/v1/transfers", headers=h, json=transfer_body(ledger))
    second = client.post("/v1/transfers", headers=h, json=transfer_body(ledger))
    assert first.status_code == second.status_code == 201
    assert first.json() == second.json()
    assert "Idempotent-Replayed" not in first.headers
    assert second.headers["Idempotent-Replayed"] == "true"
    assert client.get(f"/v1/accounts/{ledger['bob']['id']}").json()["balance"] == 10


def test_same_key_different_body_rejected(client: TestClient, ledger: dict[str, Any]) -> None:
    h = {"Idempotency-Key": "pay-456"}
    assert client.post("/v1/transfers", headers=h, json=transfer_body(ledger)).status_code == 201
    r = client.post("/v1/transfers", headers=h, json=transfer_body(ledger, 11))
    assert r.status_code == 422
    assert r.json()["type"].endswith("/idempotency_key_reused")


def test_keys_are_scoped_per_endpoint(client: TestClient, ledger: dict[str, Any]) -> None:
    h = {"Idempotency-Key": "shared"}
    assert client.post("/v1/transfers", headers=h, json=transfer_body(ledger)).status_code == 201
    entry = deposit(client, ledger["cash"]["id"], ledger["alice"]["id"], 5)
    r = client.post(f"/v1/entries/{entry['id']}/reverse", headers=h)
    assert r.status_code == 201


def test_failed_requests_are_not_cached(client: TestClient, ledger: dict[str, Any]) -> None:
    h = {"Idempotency-Key": "retry-me"}
    big = transfer_body(ledger, 5000)
    assert client.post("/v1/transfers", headers=h, json=big).status_code == 422
    deposit(client, ledger["cash"]["id"], ledger["alice"]["id"], 5000)
    assert client.post("/v1/transfers", headers=h, json=big).status_code == 201


def test_account_creation_is_optionally_idempotent(client: TestClient) -> None:
    body = {"code": "idem", "name": "x", "type": "asset", "currency": "USD"}
    h = {"Idempotency-Key": "acct-1"}
    a = client.post("/v1/accounts", headers=h, json=body)
    b = client.post("/v1/accounts", headers=h, json=body)
    assert a.status_code == b.status_code == 201
    assert a.json()["id"] == b.json()["id"]


def test_key_length_validated(client: TestClient, ledger: dict[str, Any]) -> None:
    r = client.post(
        "/v1/transfers", headers={"Idempotency-Key": "k" * 256}, json=transfer_body(ledger)
    )
    assert r.status_code == 422


def test_concurrent_duplicates_execute_exactly_once(
    client: TestClient, db: Database, ledger: dict[str, Any]
) -> None:
    """20 threads fire the same keyed transfer at once; money moves exactly once."""
    body = transfer_body(ledger, 7)
    barrier = threading.Barrier(20)

    def fire(_: int) -> tuple[int, str, bool]:
        barrier.wait()
        r = client.post("/v1/transfers", headers={"Idempotency-Key": "race"}, json=body)
        return r.status_code, r.json()["id"], r.headers.get("Idempotent-Replayed") == "true"

    with ThreadPoolExecutor(20) as pool:
        results = list(pool.map(fire, range(20)))
    assert {status for status, _, _ in results} == {201}
    assert len({entry_id for _, entry_id, _ in results}) == 1
    assert sum(1 for *_, replayed in results if not replayed) == 1
    with db.session() as s:
        assert svc.get_account(s, uuid.UUID(ledger["bob"]["id"])).balance == 7


def test_execute_without_key_runs_every_time(db: Database) -> None:
    calls = []

    def op(_: object) -> tuple[int, dict[str, Any]]:
        calls.append(1)
        return 200, {"n": len(calls)}

    for _ in range(2):
        idempotency.execute(db, scope="t", key=None, request_hash="h", operation=op)
    assert len(calls) == 2


def test_execute_rejects_hash_mismatch_and_empty_key(db: Database) -> None:
    def op(_: object) -> tuple[int, dict[str, Any]]:
        return 200, {}

    idempotency.execute(db, scope="t", key="k", request_hash="a", operation=op)
    with pytest.raises(IdempotencyKeyReused):
        idempotency.execute(db, scope="t", key="k", request_hash="b", operation=op)
    with pytest.raises(ValidationFailed):
        idempotency.execute(db, scope="t", key="", request_hash="a", operation=op)


def test_fingerprint_is_order_independent() -> None:
    assert idempotency.fingerprint("s", {"a": 1, "b": 2}) == idempotency.fingerprint(
        "s", {"b": 2, "a": 1}
    )
    assert idempotency.fingerprint("s", {"a": 1}) != idempotency.fingerprint("t", {"a": 1})


def test_purge_expired(db: Database) -> None:
    import datetime as dt

    from sqlalchemy import text

    def op(_: object) -> tuple[int, dict[str, Any]]:
        return 200, {}

    idempotency.execute(db, scope="t", key="old", request_hash="a", operation=op)
    idempotency.execute(db, scope="t", key="new", request_hash="a", operation=op)
    with db.engine.begin() as c:
        c.execute(
            text(
                "UPDATE idempotency_keys SET created_at = now() - interval '2 days' "
                "WHERE key = 'old'"
            )
        )
    n = db.transact(lambda s: idempotency.purge_expired(s, older_than=dt.timedelta(hours=24)))
    assert n == 1
