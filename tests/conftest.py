"""Test fixtures. Tests run against a real Postgres: the guards under test (triggers,
constraints, row locks) only exist there.

Set ``LEDGER_TEST_DATABASE_URL`` to a server you can create databases on; the default
matches the CI service container. A fresh database is created once per session and
migrated with Alembic, and every test starts from empty tables.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from ledger import auth
from ledger.api.app import create_app
from ledger.config import Settings
from ledger.db import Database
from ledger.domain import AccountType
from ledger.models import Account
from ledger.services import ledger as svc

ROOT = Path(__file__).resolve().parents[1]
BASE_URL = os.environ.get(
    "LEDGER_TEST_DATABASE_URL", "postgresql+psycopg://postgres:postgres@localhost:5432/postgres"
)
TABLES = (
    "reconciliation_items, reconciliation_runs, "
    "webhook_attempts, webhook_deliveries, webhook_events, webhook_endpoints, "
    "holds, postings, journal_entries, accounts, idempotency_keys, api_keys"
)


def alembic_config(url: str) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    cfg.attributes["configure_logger"] = False
    return cfg


def create_database(name: str) -> str:
    admin = create_engine(BASE_URL, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        c.execute(text(f'CREATE DATABASE "{name}"'))
    admin.dispose()
    return make_url(BASE_URL).set(database=name).render_as_string(hide_password=False)


def drop_database(name: str) -> None:
    admin = create_engine(BASE_URL, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    admin.dispose()


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    name = f"ledger_test_{os.getpid()}"
    url = create_database(name)
    command.upgrade(alembic_config(url), "head")
    yield url
    drop_database(name)


@pytest.fixture(scope="session")
def settings(database_url: str) -> Settings:
    return Settings(database_url=database_url, db_pool_size=20, db_max_overflow=20)


@pytest.fixture(scope="session")
def db(settings: Settings) -> Iterator[Database]:
    database = Database(settings)
    yield database
    database.dispose()


def truncate(db: Database) -> None:
    with db.engine.begin() as c:
        c.execute(text(f"TRUNCATE {TABLES} RESTART IDENTITY CASCADE"))


@pytest.fixture(autouse=True)
def _clean(request: pytest.FixtureRequest) -> Iterator[None]:
    yield
    if "db" in request.fixturenames:
        truncate(request.getfixturevalue("db"))


def make_key(db: Database, *scopes: str, name: str = "test") -> str:
    """Create an API key (every scope when none are given) and return its plaintext."""
    wanted = scopes or tuple(auth.SCOPES)
    return db.transact(lambda s: auth.create_key(s, name=name, scopes=wanted)[1])


def bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


@pytest.fixture
def client(settings: Settings, db: Database) -> Iterator[TestClient]:
    """API client authenticated with an all-scopes key (auth itself: test_auth.py)."""
    with TestClient(create_app(settings, db), headers=bearer(make_key(db, name="admin"))) as c:
        yield c


class Factory:
    """Small helpers to set up ledgers tersely in tests."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def account(
        self,
        code: str | None = None,
        *,
        type: AccountType = AccountType.LIABILITY,
        currency: str = "USD",
        allow_negative: bool = False,
        **kw: Any,
    ) -> Account:
        return self.db.transact(
            lambda s: svc.create_account(
                s,
                code=code or f"acct:{uuid.uuid4().hex[:10]}",
                name=kw.pop("name", code or "test account"),
                type=type,
                currency=currency,
                allow_negative=allow_negative,
                **kw,
            )
        )

    def reload(self, account: Account) -> Account:
        with self.db.session() as s:
            return svc.get_account(s, account.id)


@pytest.fixture
def factory(db: Database) -> Factory:
    return Factory(db)
