"""End to end over real HTTP: API -> outbox -> worker -> reference receiver."""

from __future__ import annotations

import json
import threading
import urllib.request
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from ledger.api.app import create_app
from ledger.config import Settings
from ledger.db import Database
from ledger.webhooks.receiver import Server, State, make_handler
from ledger.webhooks.worker import Worker, make_client
from tests.conftest import bearer, make_key
from tests.webhook_helpers import drain


@pytest.fixture
def receiver() -> Iterator[tuple[str, State]]:
    state = State(fail_first=1)
    server = Server(("127.0.0.1", 0), make_handler(state))
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{server.server_address[1]}", state
    server.shutdown()


def received(base: str) -> dict[str, Any]:
    with urllib.request.urlopen(f"{base}/received") as r:
        return json.load(r)  # type: ignore[no-any-return]


def test_api_to_receiver(settings: Settings, db: Database, receiver: tuple[str, State]) -> None:
    base, state = receiver
    local = settings.model_copy(update={"webhook_allow_http": True})
    with TestClient(create_app(local, db), headers=bearer(make_key(db))) as api:
        ep = api.post("/v1/webhook-endpoints", json={"url": f"{base}/hook"}).json()
        state.secret = ep["secret"]
        accts = [
            api.post(
                "/v1/accounts",
                json={"code": code, "name": code, "type": t, "currency": "USD"},
            ).json()
            for code, t in (("e2e:cash", "asset"), ("e2e:alice", "liability"))
        ]
        r = api.post(
            "/v1/entries",
            headers={"Idempotency-Key": "e2e-1"},
            json={
                "postings": [
                    {
                        "account_id": accts[0]["id"],
                        "direction": "debit",
                        "amount": 500,
                        "currency": "USD",
                    },
                    {
                        "account_id": accts[1]["id"],
                        "direction": "credit",
                        "amount": 500,
                        "currency": "USD",
                    },
                ]
            },
        )
        assert r.status_code == 201
        # An idempotent replay must not emit a second event.
        r2 = api.post(
            "/v1/entries", headers={"Idempotency-Key": "e2e-1"}, json=json.loads(r.request.content)
        )
        assert r2.headers["Idempotent-Replayed"] == "true"

        with make_client(local) as http:
            worker = Worker(db, local, http)
            drain(worker, db)
            worker.close()

        got = received(base)
        assert got["rejected"] == 0
        assert [e["type"] for e in sorted(got["events"], key=lambda e: e["seq"])] == [
            "account.created",
            "account.created",
            "entry.posted",
        ]
        # The receiver answered 503 once, so one event needed a second attempt.
        assert got["requests"] == 4
        assert sorted(e["attempt"] for e in got["events"]) == [1, 1, 2]

        # A redelivery of something already processed is acknowledged and deduped.
        d = api.get(f"/v1/webhook-endpoints/{ep['id']}/deliveries").json()["data"][0]
        assert api.post(f"/v1/webhook-deliveries/{d['id']}/redeliver").status_code == 202
        with make_client(local) as http:
            worker = Worker(db, local, http)
            assert len(worker.run_once()) == 1
            worker.close()
        assert received(base)["duplicates"] == 1

        # A receiver holding the wrong secret rejects (401) and the worker retries.
        state.secret = "whsec_wrong"
        assert api.post(f"/v1/webhook-endpoints/{ep['id']}/ping").status_code == 202
        with make_client(local) as http:
            worker = Worker(db, local, http)
            worker.run_once()
            worker.close()
        assert received(base)["rejected"] == 1
        dead_or_pending = api.get(
            f"/v1/webhook-endpoints/{ep['id']}/deliveries", params={"status": "pending"}
        ).json()["data"]
        assert [x["event_type"] for x in dead_or_pending] == ["ping"]
        assert dead_or_pending[0]["last_status_code"] == 401
