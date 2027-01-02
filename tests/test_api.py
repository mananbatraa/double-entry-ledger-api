"""HTTP API: routes, status codes, problem+json errors, pagination."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi.testclient import TestClient


def key() -> dict[str, str]:
    return {"Idempotency-Key": uuid.uuid4().hex}


def create(client: TestClient, code: str, type: str = "liability", **kw: Any) -> dict[str, Any]:
    r = client.post(
        "/v1/accounts", json={"code": code, "name": code, "type": type, "currency": "USD", **kw}
    )
    assert r.status_code == 201, r.text
    return r.json()  # type: ignore[no-any-return]


def deposit(client: TestClient, cash: str, wallet: str, amount: int, **kw: Any) -> dict[str, Any]:
    r = client.post(
        "/v1/entries",
        headers=key(),
        json={
            "description": "deposit",
            "postings": [
                {"account_id": cash, "direction": "debit", "amount": amount, "currency": "USD"},
                {"account_id": wallet, "direction": "credit", "amount": amount, "currency": "USD"},
            ],
            **kw,
        },
    )
    assert r.status_code == 201, r.text
    return r.json()  # type: ignore[no-any-return]


def test_health(client: TestClient) -> None:
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/readyz").json() == {"status": "ready"}


def test_openapi_lists_routes(client: TestClient) -> None:
    paths = client.get("/openapi.json").json()["paths"]
    assert {"/v1/accounts", "/v1/entries", "/v1/transfers", "/v1/reports/trial-balance"} <= set(
        paths
    )


def test_account_crud(client: TestClient) -> None:
    a = create(client, "customer:1:wallet", metadata={"customer": 1})
    assert a["normal_balance"] == "credit"
    assert a["balance"] == 0
    assert a["metadata"] == {"customer": 1}
    assert client.get(f"/v1/accounts/{a['id']}").json()["code"] == "customer:1:wallet"
    assert client.get("/v1/accounts/by-code/customer:1:wallet").json()["id"] == a["id"]

    r = client.post(
        "/v1/accounts",
        json={"code": "customer:1:wallet", "name": "x", "type": "liability", "currency": "USD"},
    )
    assert r.status_code == 409
    assert r.headers["content-type"] == "application/problem+json"
    assert r.json()["type"].endswith("/conflict")


def test_account_validation(client: TestClient) -> None:
    bad = {"code": "x", "name": "x", "type": "liability", "currency": "usd"}
    assert client.post("/v1/accounts", json=bad).status_code == 422
    bad = {"code": "has space", "name": "x", "type": "liability", "currency": "USD"}
    assert client.post("/v1/accounts", json=bad).status_code == 422
    bad = {"code": "x", "name": "x", "type": "bogus", "currency": "USD"}
    assert client.post("/v1/accounts", json=bad).status_code == 422
    assert client.get(f"/v1/accounts/{uuid.uuid4()}").status_code == 404


def test_list_accounts_paginates(client: TestClient) -> None:
    for i in range(5):
        create(client, f"acct:{i}")
    seen: list[str] = []
    cursor = None
    while True:
        params: dict[str, Any] = {"limit": 2}
        if cursor:
            params["cursor"] = cursor
        page = client.get("/v1/accounts", params=params).json()
        seen += [a["code"] for a in page["data"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == [f"acct:{i}" for i in range(5)]
    assert client.get("/v1/accounts", params={"cursor": "%%%"}).status_code == 422


def test_entry_lifecycle(client: TestClient) -> None:
    cash = create(client, "cash", "asset")
    alice = create(client, "alice")
    entry = deposit(
        client, cash["id"], alice["id"], 2500, external_ref="stmt-1", effective_date="2026-12-01"
    )
    assert entry["seq"] >= 1
    assert len(entry["postings"]) == 2
    assert entry["effective_date"] == "2026-12-01"
    assert client.get(f"/v1/entries/{entry['id']}").json()["id"] == entry["id"]
    assert client.get(f"/v1/accounts/{alice['id']}").json()["balance"] == 2500

    bal = client.get(f"/v1/accounts/{alice['id']}/balance").json()
    assert bal["balance"] == 2500
    assert bal["as_of"] is None
    past = client.get(f"/v1/accounts/{alice['id']}/balance", params={"as_of": "2026-11-30"})
    assert past.json()["balance"] == 0

    postings = client.get(f"/v1/accounts/{alice['id']}/postings").json()
    assert [p["direction"] for p in postings["data"]] == ["credit"]

    listed = client.get("/v1/entries", params={"external_ref": "stmt-1"}).json()
    assert [e["id"] for e in listed["data"]] == [entry["id"]]

    early = client.post(
        f"/v1/entries/{entry['id']}/reverse", headers=key(), json={"effective_date": "2026-11-30"}
    )
    assert early.status_code == 422
    assert early.json()["type"].endswith("/validation_failed")
    assert early.json()["extra"] == {"original_effective_date": "2026-12-01"}

    rev = client.post(f"/v1/entries/{entry['id']}/reverse", headers=key())
    assert rev.status_code == 201
    assert rev.json()["reverses_entry_id"] == entry["id"]
    assert client.get(f"/v1/accounts/{alice['id']}").json()["balance"] == 0
    again = client.post(f"/v1/entries/{entry['id']}/reverse", headers=key())
    assert again.status_code == 409
    assert again.json()["type"].endswith("/already_reversed")


def test_entry_errors(client: TestClient) -> None:
    cash = create(client, "cash", "asset")
    alice = create(client, "alice")
    body = {
        "postings": [
            {"account_id": cash["id"], "direction": "debit", "amount": 5, "currency": "USD"},
            {"account_id": alice["id"], "direction": "credit", "amount": 4, "currency": "USD"},
        ]
    }
    r = client.post("/v1/entries", headers=key(), json=body)
    assert r.status_code == 422
    assert r.json()["type"].endswith("/unbalanced_entry")
    assert r.json()["extra"] == {"imbalance": {"USD": 1}}

    r = client.post("/v1/entries", json=body)
    assert r.status_code == 400
    assert r.json()["type"].endswith("/idempotency_key_missing")

    body["postings"][1]["amount"] = 0
    assert client.post("/v1/entries", headers=key(), json=body).status_code == 422
    body["postings"][1]["amount"] = 5
    body["postings"][1]["account_id"] = str(uuid.uuid4())
    assert client.post("/v1/entries", headers=key(), json=body).status_code == 404
    body["extra_field"] = 1
    assert client.post("/v1/entries", headers=key(), json=body).status_code == 422


def test_transfer_and_insufficient_funds(client: TestClient) -> None:
    cash = create(client, "cash", "asset")
    alice = create(client, "alice")
    bob = create(client, "bob")
    deposit(client, cash["id"], alice["id"], 100)
    t = {"source_account_id": alice["id"], "destination_account_id": bob["id"], "amount": 60}
    r = client.post("/v1/transfers", headers=key(), json=t)
    assert r.status_code == 201
    r = client.post("/v1/transfers", headers=key(), json=t)
    assert r.status_code == 422
    problem = r.json()
    assert problem["type"].endswith("/insufficient_funds")
    assert problem["extra"]["balance"] == 40
    assert client.get(f"/v1/accounts/{bob['id']}").json()["balance"] == 60


def test_entries_pagination_and_account_filter(client: TestClient) -> None:
    cash = create(client, "cash", "asset")
    alice = create(client, "alice")
    bob = create(client, "bob")
    for _ in range(3):
        deposit(client, cash["id"], alice["id"], 1)
    deposit(client, cash["id"], bob["id"], 1)
    page1 = client.get("/v1/entries", params={"limit": 3}).json()
    assert len(page1["data"]) == 3
    assert page1["next_cursor"]
    page2 = client.get("/v1/entries", params={"limit": 3, "cursor": page1["next_cursor"]}).json()
    assert len(page2["data"]) == 1
    assert page2["next_cursor"] is None
    only_bob = client.get("/v1/entries", params={"account_id": bob["id"]}).json()
    assert len(only_bob["data"]) == 1
    p = client.get(f"/v1/accounts/{alice['id']}/postings", params={"limit": 2}).json()
    assert len(p["data"]) == 2
    assert p["next_cursor"]
    rest = client.get(
        f"/v1/accounts/{alice['id']}/postings", params={"cursor": p["next_cursor"]}
    ).json()
    assert len(rest["data"]) == 1


def test_reports(client: TestClient) -> None:
    cash = create(client, "cash", "asset")
    alice = create(client, "alice")
    deposit(client, cash["id"], alice["id"], 42)
    tb = client.get("/v1/reports/trial-balance").json()
    assert tb == {
        "balanced": True,
        "currencies": [
            {"currency": "USD", "debit_total": 42, "credit_total": 42, "balanced": True}
        ],
    }
    integrity = client.get("/v1/reports/integrity").json()
    assert integrity["ok"] is True
    assert integrity["accounts_checked"] == 2


def test_page_size_capped_by_settings(client: TestClient) -> None:
    client.app.state.settings.max_page_size = 2  # type: ignore[attr-defined]
    try:
        for i in range(3):
            create(client, f"a{i}")
        assert len(client.get("/v1/accounts", params={"limit": 50}).json()["data"]) == 2
    finally:
        client.app.state.settings.max_page_size = 200  # type: ignore[attr-defined]
