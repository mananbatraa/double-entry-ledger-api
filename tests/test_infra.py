"""Transaction retries, error mapping and the CLI."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, OperationalError

from ledger import cli
from ledger.api.app import create_app
from ledger.config import Settings
from ledger.db import Database, is_retryable
from tests.test_api import create, deposit


class FakePgError(Exception):
    def __init__(self, sqlstate: str) -> None:
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


def pg_error(sqlstate: str) -> OperationalError:
    return OperationalError("stmt", {}, FakePgError(sqlstate))


def test_is_retryable() -> None:
    assert is_retryable(pg_error("40001"))
    assert is_retryable(pg_error("40P01"))
    assert not is_retryable(pg_error("23505"))
    assert not is_retryable(ValueError())


def test_transact_retries_serialization_failures(db: Database) -> None:
    attempts = []

    def flaky(s: Any) -> int:
        attempts.append(1)
        s.execute(text("SELECT 1"))
        if len(attempts) < 3:
            raise pg_error("40001")
        return 42

    assert db.transact(flaky) == 42
    assert len(attempts) == 3


def test_transact_gives_up_after_max_retries(db: Database) -> None:
    attempts = []

    def always(_: Any) -> None:
        attempts.append(1)
        raise pg_error("40P01")

    with pytest.raises(DBAPIError):
        db.transact(always, retries=2)
    assert len(attempts) == 3


def test_transact_does_not_retry_other_errors(db: Database) -> None:
    attempts = []

    def broken(_: Any) -> None:
        attempts.append(1)
        raise pg_error("23505")

    with pytest.raises(DBAPIError):
        db.transact(broken)
    assert len(attempts) == 1


def test_contention_maps_to_503(settings: Settings, db: Database) -> None:
    app = create_app(settings, db)

    @app.get("/boom/{kind}")
    def boom(kind: str) -> None:
        raise pg_error("40001" if kind == "retry" else "XX000")

    with TestClient(app, raise_server_exceptions=False) as c:
        r = c.get("/boom/retry")
        assert r.status_code == 503
        assert r.json()["type"].endswith("/contention")
        assert c.get("/boom/other").status_code == 500


def test_cli_verify_and_purge(
    client: TestClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cash = create(client, "cash", "asset")
    alice = create(client, "alice")
    deposit(client, cash["id"], alice["id"], 10)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)

    assert cli.main(["verify"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["trial_balance"] == [{"currency": "USD", "debits": 10, "credits": 10}]

    assert cli.main(["purge-idempotency-keys", "--hours", "1"]) == 0
    assert "purged 0" in capsys.readouterr().out


def test_cli_verify_fails_on_drift(
    client: TestClient,
    db: Database,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cash = create(client, "cash", "asset")
    alice = create(client, "alice")
    deposit(client, cash["id"], alice["id"], 10)
    with db.engine.begin() as c:
        c.execute(text("UPDATE accounts SET debit_total = 11 WHERE code = 'cash'"))
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    assert cli.main(["verify"]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False


def test_cli_migrate_is_idempotent(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    assert cli.main(["migrate"]) == 0


def test_cli_reconcile(
    client: TestClient,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    cash = create(client, "cash", "asset")
    alice = create(client, "alice")
    deposit(client, cash["id"], alice["id"], 1234)
    today = dt.datetime.now(dt.UTC).date().isoformat()
    monkeypatch.setattr(cli, "get_settings", lambda: settings)

    good = tmp_path / "good.csv"
    good.write_text(f"date,amount,memo\n{today},12.34,deposit\n")
    assert cli.main(["reconcile", str(good), "--account", "cash", "--closing-balance", "1234"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert (out["status"], out["matched"], out["exceptions"]) == ("reconciled", 1, [])
    assert out["statement_filename"] == "good.csv"

    bad = tmp_path / "bad.csv"
    bad.write_text(f"date,amount,memo\n{today},12.34,deposit\n{today},-2.00,fee\n")
    assert cli.main(["reconcile", str(bad), "--account", "cash", "--window", "0"]) == 2
    out = json.loads(capsys.readouterr().out)
    assert [e["kind"] for e in out["exceptions"]] == ["statement_only"]
    assert out["date_window_days"] == 0
