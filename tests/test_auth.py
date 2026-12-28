"""API keys: authentication, scopes, per-key idempotency, key management (API and CLI)."""

from __future__ import annotations

import datetime as dt
import json
import re
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY
from sqlalchemy import select, text

from ledger import auth, cli
from ledger.api.app import create_app
from ledger.config import Settings
from ledger.db import Database
from ledger.errors import Unauthenticated
from ledger.models import ApiKey
from tests.conftest import bearer, make_key


def failures(reason: str) -> float:
    return REGISTRY.get_sample_value("ledger_auth_failures_total", {"reason": reason}) or 0.0


@pytest.fixture
def anon(settings: Settings, db: Database) -> Iterator[TestClient]:
    """A client that sends no credentials unless a test passes them."""
    with TestClient(create_app(settings, db)) as c:
        yield c


def account_body(code: str) -> dict[str, str]:
    return {"code": code, "name": code, "type": "asset", "currency": "USD"}


# ------------------------------------------------------------------ authentication


def test_missing_key_is_401_with_challenge(anon: TestClient) -> None:
    before = failures("missing")
    r = anon.get("/v1/accounts")
    assert r.status_code == 401
    assert r.headers["WWW-Authenticate"] == 'Bearer realm="ledger"'
    assert r.headers["content-type"] == "application/problem+json"
    assert r.json()["type"].endswith("/unauthenticated")
    assert failures("missing") == before + 1


def test_non_bearer_scheme_counts_as_missing(anon: TestClient, db: Database) -> None:
    key = make_key(db)
    r = anon.get("/v1/accounts", headers={"Authorization": f"Basic {key}"})
    assert r.status_code == 401


@pytest.mark.parametrize(
    "token",
    ["nope", "ldgr_short_x", "ldgr_ABCDEF012345_" + "a" * 43, "ldgr_0123456789ab_" + "a" * 42],
)
def test_malformed_key_is_401(anon: TestClient, token: str) -> None:
    before = failures("malformed")
    assert anon.get("/v1/accounts", headers=bearer(token)).status_code == 401
    assert failures("malformed") == before + 1


def test_unknown_key_and_wrong_secret_look_the_same(anon: TestClient, db: Database) -> None:
    real = make_key(db)
    public_id = real.split("_")[1]
    unknown = "ldgr_0123456789ab_" + "A" * 43
    wrong_secret = f"ldgr_{public_id}_" + "B" * 43
    before = failures("unknown")
    a = anon.get("/v1/accounts", headers=bearer(unknown))
    b = anon.get("/v1/accounts", headers=bearer(wrong_secret))
    assert a.status_code == b.status_code == 401
    # Same body: a caller cannot tell whether a public id exists.
    assert a.json() == b.json()
    assert failures("unknown") == before + 2
    assert anon.get("/v1/accounts", headers=bearer(real)).status_code == 200


def test_valid_key_and_whoami(anon: TestClient, db: Database) -> None:
    key = make_key(db, "ledger:read", name="reporting")
    r = anon.get("/v1/me", headers=bearer(key))
    assert r.status_code == 200
    body = r.json()
    assert body["name"] == "reporting"
    assert body["scopes"] == ["ledger:read"]
    assert body["auth_enabled"] is True
    assert uuid.UUID(body["key_id"])


def test_health_metrics_and_docs_stay_public(anon: TestClient) -> None:
    for path in ("/healthz", "/readyz", "/metrics", "/openapi.json"):
        assert anon.get(path).status_code == 200, path


def test_revoked_key_is_rejected_at_once(client: TestClient, anon: TestClient) -> None:
    created = client.post("/v1/api-keys", json={"name": "temp", "scopes": ["ledger:read"]}).json()
    headers = bearer(created["key"])
    assert anon.get("/v1/accounts", headers=headers).status_code == 200
    r = client.post(f"/v1/api-keys/{created['id']}/revoke")
    assert r.status_code == 200
    revoked_at = r.json()["revoked_at"]
    assert revoked_at is not None
    before = failures("revoked")
    assert anon.get("/v1/accounts", headers=headers).status_code == 401
    assert failures("revoked") == before + 1
    # Revoking again keeps the first revocation time.
    assert client.post(f"/v1/api-keys/{created['id']}/revoke").json()["revoked_at"] == revoked_at


def test_expired_key_is_rejected(client: TestClient, anon: TestClient, db: Database) -> None:
    soon = dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)
    created = client.post(
        "/v1/api-keys",
        json={"name": "short-lived", "scopes": ["ledger:read"], "expires_at": soon.isoformat()},
    ).json()
    headers = bearer(created["key"])
    assert anon.get("/v1/accounts", headers=headers).status_code == 200
    with db.engine.begin() as c:
        c.execute(
            text("UPDATE api_keys SET expires_at = now() - interval '1 second' WHERE id = :id"),
            {"id": created["id"]},
        )
    before = failures("expired")
    assert anon.get("/v1/accounts", headers=headers).status_code == 401
    assert failures("expired") == before + 1


def test_auth_can_be_disabled_for_local_use(settings: Settings, db: Database) -> None:
    app = create_app(settings.model_copy(update={"auth_enabled": False}), db)
    with TestClient(app) as c:
        assert c.post("/v1/accounts", json=account_body("anon:cash")).status_code == 201
        me = c.get("/v1/me").json()
        assert me["auth_enabled"] is False
        assert me["key_id"] is None
        assert set(me["scopes"]) == set(auth.SCOPES)


# ------------------------------------------------------------------ scopes


def test_scopes_are_enforced(anon: TestClient, db: Database) -> None:
    reader = bearer(make_key(db, "ledger:read"))
    writer = bearer(make_key(db, "ledger:write"))
    assert anon.post("/v1/accounts", json=account_body("s:1"), headers=writer).status_code == 201
    assert anon.get("/v1/accounts", headers=reader).status_code == 200

    before = failures("insufficient_scope")
    r = anon.post("/v1/accounts", json=account_body("s:2"), headers=reader)
    assert r.status_code == 403
    assert r.json()["type"].endswith("/insufficient_scope")
    assert r.json()["extra"] == {"required_scope": "ledger:write"}
    assert anon.get("/v1/accounts", headers=writer).status_code == 403
    assert anon.get("/v1/webhook-endpoints", headers=reader).status_code == 403
    assert anon.get("/v1/api-keys", headers=reader).status_code == 403
    assert failures("insufficient_scope") == before + 4


def test_auth_runs_before_body_validation(anon: TestClient, db: Database) -> None:
    """An unauthenticated caller learns nothing about the request schema."""
    assert anon.post("/v1/transfers", json={"bogus": 1}).status_code == 401
    reader = bearer(make_key(db, "ledger:read"))
    assert anon.post("/v1/transfers", json={"bogus": 1}, headers=reader).status_code == 403


def v1_operations(client: TestClient) -> list[tuple[str, str, dict[str, Any]]]:
    """Every /v1 operation, from the OpenAPI document (independent of how FastAPI
    nests included routers internally)."""
    doc = client.get("/openapi.json").json()
    return [
        (method.upper(), path, op)
        for path, ops in doc["paths"].items()
        if path.startswith("/v1")
        for method, op in ops.items()
    ]


def test_every_v1_route_declares_a_scope(anon: TestClient) -> None:
    ops = v1_operations(anon)
    assert len(ops) > 30
    undeclared = [p for _, p, op in ops if "x-required-scope" not in op and p != "/v1/me"]
    assert undeclared == []
    for method, path, op in ops:
        scope = op.get("x-required-scope")
        assert scope is None or scope in auth.SCOPES
        if scope is None or scope == "api_keys:manage":
            continue
        # Reads need a :read scope, anything that changes state a :write scope.
        expected = ":read" if method == "GET" else ":write"
        assert scope.endswith(expected), (method, path, scope)


def test_every_v1_route_refuses_anonymous_callers(anon: TestClient) -> None:
    """Calls every operation for real (path params filled in), with no credentials."""
    ops = v1_operations(anon)
    assert len(ops) > 30
    for method, path, _ in ops:
        url = re.sub(r"\{[^}]+\}", str(uuid.uuid4()), path)
        resp = anon.request(method, url, json={})
        assert resp.status_code == 401, (method, path, resp.status_code)


def test_openapi_documents_scopes_and_scheme(anon: TestClient) -> None:
    doc = anon.get("/openapi.json").json()
    assert doc["components"]["securitySchemes"]["ApiKey"]["scheme"] == "bearer"
    op = doc["paths"]["/v1/transfers"]["post"]
    assert op["x-required-scope"] == "ledger:write"
    assert "`ledger:write`" in op["description"]
    assert {"ApiKey": []} in op["security"]


# ------------------------------------------------------------------ idempotency per key


def test_idempotency_keys_are_per_api_key(anon: TestClient, db: Database) -> None:
    a = {**bearer(make_key(db, name="a")), "Idempotency-Key": "same-key"}
    b = {**bearer(make_key(db, name="b")), "Idempotency-Key": "same-key"}
    ra = anon.post("/v1/accounts", json=account_body("idem:a"), headers=a)
    # Another client choosing the same key neither collides (422) nor gets A's response.
    rb = anon.post("/v1/accounts", json=account_body("idem:b"), headers=b)
    assert ra.status_code == rb.status_code == 201
    assert ra.json()["id"] != rb.json()["id"]
    assert "Idempotent-Replayed" not in rb.headers
    # Within one client the key still replays.
    again = anon.post("/v1/accounts", json=account_body("idem:a"), headers=a)
    assert again.headers["Idempotent-Replayed"] == "true"
    assert again.json()["id"] == ra.json()["id"]
    with db.session() as s:
        owners = s.execute(text("SELECT count(DISTINCT owner) FROM idempotency_keys")).scalar()
    assert owners == 2


# ------------------------------------------------------------------ key management


def test_create_key_returns_secret_once_and_stores_only_a_digest(
    client: TestClient, anon: TestClient, db: Database
) -> None:
    r = client.post("/v1/api-keys", json={"name": "ci", "scopes": ["ledger:write", "ledger:read"]})
    assert r.status_code == 201
    created = r.json()
    plaintext = created["key"]
    assert plaintext.startswith(f"ldgr_{created['public_id']}_")
    assert created["scopes"] == ["ledger:read", "ledger:write"]
    listed = client.get("/v1/api-keys").json()
    assert all("key" not in k for k in listed)
    assert client.get(f"/v1/api-keys/{created['id']}").json()["name"] == "ci"
    secret = plaintext.split("_", 2)[2]  # the secret itself may contain "_"
    with db.session() as s:
        row = s.scalars(select(ApiKey).where(ApiKey.id == uuid.UUID(created["id"]))).one()
        dumped = json.dumps([str(getattr(row, c.key)) for c in ApiKey.__table__.columns])
    assert secret not in dumped
    assert row.secret_sha256 == auth.digest(secret)
    assert anon.get("/v1/me", headers=bearer(plaintext)).json()["name"] == "ci"


def test_key_cannot_grant_scopes_it_does_not_hold(anon: TestClient, db: Database) -> None:
    manager = bearer(make_key(db, "api_keys:manage", "ledger:read"))
    r = anon.post("/v1/api-keys", json={"name": "x", "scopes": ["ledger:write"]}, headers=manager)
    assert r.status_code == 403
    assert r.json()["extra"] == {"required_scope": "ledger:write"}
    ok = anon.post("/v1/api-keys", json={"name": "x", "scopes": ["ledger:read"]}, headers=manager)
    assert ok.status_code == 201


@pytest.mark.parametrize(
    "body",
    [
        {"name": "x", "scopes": []},
        {"name": "x", "scopes": ["ledger:admin"]},
        {"name": "", "scopes": ["ledger:read"]},
        {"name": "x", "scopes": ["ledger:read"], "expires_at": "2000-01-01T00:00:00Z"},
        {"name": "x", "scopes": ["ledger:read"], "extra": 1},
    ],
)
def test_invalid_key_requests_are_422(client: TestClient, body: dict[str, object]) -> None:
    assert client.post("/v1/api-keys", json=body).status_code == 422


def test_unknown_key_id_is_404(client: TestClient) -> None:
    assert client.get(f"/v1/api-keys/{uuid.uuid4()}").status_code == 404
    assert client.post(f"/v1/api-keys/{uuid.uuid4()}/revoke").status_code == 404


def test_last_used_is_refreshed_at_most_once_per_interval(db: Database) -> None:
    plaintext = make_key(db)
    t0 = dt.datetime(2030, 1, 1, tzinfo=dt.UTC)
    interval = dt.timedelta(seconds=60)

    def use(at: dt.datetime) -> dt.datetime | None:
        db.transact(lambda s: auth.authenticate(s, plaintext, touch_interval=interval, now=at))
        with db.session() as s:
            return s.scalars(select(ApiKey.last_used_at)).one()

    assert use(t0) == t0
    assert use(t0 + dt.timedelta(seconds=30)) == t0
    assert use(t0 + dt.timedelta(seconds=61)) == t0 + dt.timedelta(seconds=61)


def test_authenticate_rejects_without_revealing_reason(db: Database) -> None:
    plaintext = make_key(db)
    db.transact(lambda s: auth.revoke_key(s, auth.find_key(s, plaintext.split("_")[1])))
    with pytest.raises(Unauthenticated) as exc:
        db.transact(lambda s: auth.authenticate(s, plaintext))
    assert exc.value.detail == "the API key is not valid"


def test_cli_create_list_revoke(
    settings: Settings,
    db: Database,
    anon: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "get_settings", lambda: settings)

    assert cli.main(["api-keys", "create", "--name", "ops", "--scope", "all", "-q"]) == 0
    plaintext = capsys.readouterr().out.strip()
    assert set(anon.get("/v1/me", headers=bearer(plaintext)).json()["scopes"]) == set(auth.SCOPES)

    args = ["api-keys", "create", "--name", "ro", "--scope", "ledger:read,webhooks:read"]
    assert cli.main([*args, "--expires-in-days", "30"]) == 0
    created = json.loads(capsys.readouterr().out)
    assert created["scopes"] == ["ledger:read", "webhooks:read"]
    assert created["expires_at"] is not None

    assert cli.main(["api-keys", "list"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [k["name"] for k in listed] == ["ops", "ro"]
    assert all("key" not in k for k in listed)

    public_id = plaintext.split("_")[1]
    assert cli.main(["api-keys", "revoke", public_id]) == 0
    assert json.loads(capsys.readouterr().out)["revoked_at"] is not None
    assert anon.get("/v1/me", headers=bearer(plaintext)).status_code == 401

    assert cli.main(["api-keys", "create", "--name", "bad", "--scope", "nope"]) == 2
    assert cli.main(["api-keys", "revoke", "000000000000"]) == 2
