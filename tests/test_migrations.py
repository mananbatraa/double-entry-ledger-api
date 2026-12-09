"""Migrations: full round trip, and the ORM models match the migrated schema."""

from __future__ import annotations

import uuid

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect

from ledger.models import Base
from tests.conftest import alembic_config, create_database, drop_database


def test_upgrade_downgrade_round_trip() -> None:
    name = f"ledger_mig_{uuid.uuid4().hex[:8]}"
    url = create_database(name)
    try:
        cfg = alembic_config(url)
        command.upgrade(cfg, "head")
        command.downgrade(cfg, "base")
        engine = create_engine(url)
        assert set(inspect(engine).get_table_names()) == {"alembic_version"}
        engine.dispose()
        command.upgrade(cfg, "head")
    finally:
        drop_database(name)


def test_models_match_migrations(database_url: str) -> None:
    engine = create_engine(database_url)
    with engine.connect() as conn:
        ctx = MigrationContext.configure(conn, opts={"compare_type": True})
        diff = compare_metadata(ctx, Base.metadata)
    engine.dispose()
    assert diff == []
