"""The database enforces the ledger invariants on its own, even against raw SQL."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from ledger.db import Database
from ledger.domain import AccountType, Direction, PostingSpec
from ledger.services import ledger as svc
from tests.conftest import Factory


@pytest.fixture
def posted(db: Database, factory: Factory) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    cash = factory.account(type=AccountType.ASSET)
    alice = factory.account()
    entry = db.transact(
        lambda s: svc.post_entry(
            s,
            postings=[
                PostingSpec(cash.id, Direction.DEBIT, 100, "USD"),
                PostingSpec(alice.id, Direction.CREDIT, 100, "USD"),
            ],
        )
    )
    return entry.id, cash.id, alice.id


def _insert_entry(c: object, entry_id: uuid.UUID) -> None:
    c.execute(  # type: ignore[attr-defined]
        text("INSERT INTO journal_entries (id, effective_date) VALUES (:id, current_date)"),
        {"id": entry_id},
    )


def _insert_posting(
    c: object, entry_id: uuid.UUID, acct: uuid.UUID, d: str, amt: int, cur: str = "USD"
) -> None:
    c.execute(  # type: ignore[attr-defined]
        text(
            "INSERT INTO postings (id, entry_id, account_id, direction, amount, currency) "
            "VALUES (:id, :e, :a, :d, :amt, :cur)"
        ),
        {"id": uuid.uuid4(), "e": entry_id, "a": acct, "d": d, "amt": amt, "cur": cur},
    )


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE postings SET amount = amount + 1",
        "DELETE FROM postings",
        "UPDATE journal_entries SET description = 'edited'",
        "DELETE FROM journal_entries",
    ],
)
def test_journal_tables_are_append_only(db: Database, posted: object, sql: str) -> None:
    with pytest.raises(IntegrityError, match="append-only"), db.engine.begin() as c:
        c.execute(text(sql))


def test_unbalanced_raw_insert_fails_at_commit(db: Database, posted: tuple) -> None:  # type: ignore[type-arg]
    _, cash, alice = posted
    entry_id = uuid.uuid4()
    with pytest.raises(IntegrityError, match="unbalanced"), db.engine.begin() as c:
        _insert_entry(c, entry_id)
        _insert_posting(c, entry_id, cash, "debit", 10)
        _insert_posting(c, entry_id, alice, "credit", 9)


def test_balanced_raw_insert_is_accepted(db: Database, posted: tuple) -> None:  # type: ignore[type-arg]
    _, cash, alice = posted
    entry_id = uuid.uuid4()
    with db.engine.begin() as c:
        _insert_entry(c, entry_id)
        _insert_posting(c, entry_id, cash, "debit", 10)
        _insert_posting(c, entry_id, alice, "credit", 10)


def test_entry_without_postings_fails_at_commit(db: Database) -> None:
    with pytest.raises(IntegrityError, match="fewer than two"), db.engine.begin() as c:
        _insert_entry(c, uuid.uuid4())


def test_posting_currency_must_match_account(db: Database, posted: tuple) -> None:  # type: ignore[type-arg]
    _, cash, _alice = posted
    entry_id = uuid.uuid4()
    with (
        pytest.raises(IntegrityError, match="fk_postings_account_currency"),
        db.engine.begin() as c,
    ):
        _insert_entry(c, entry_id)
        _insert_posting(c, entry_id, cash, "debit", 10, "EUR")


def test_non_positive_amount_rejected(db: Database, posted: tuple) -> None:  # type: ignore[type-arg]
    _, cash, _ = posted
    with pytest.raises(IntegrityError, match="ck_postings_amount_positive"), db.engine.begin() as c:
        entry_id = uuid.uuid4()
        _insert_entry(c, entry_id)
        _insert_posting(c, entry_id, cash, "debit", 0)


def test_overdraft_check_constraint(db: Database, posted: tuple) -> None:  # type: ignore[type-arg]
    _, _, alice = posted
    with pytest.raises(IntegrityError, match="ck_accounts_no_overdraft"), db.engine.begin() as c:
        c.execute(text("UPDATE accounts SET debit_total = 101 WHERE id = :id"), {"id": alice})


def test_normal_balance_must_match_type(db: Database) -> None:
    with pytest.raises(IntegrityError, match="ck_accounts_normal_balance"), db.engine.begin() as c:
        c.execute(
            text(
                "INSERT INTO accounts (id, code, name, type, normal_balance, currency, "
                "allow_negative) VALUES (:id, 'x', 'x', 'asset', 'credit', 'USD', false)"
            ),
            {"id": uuid.uuid4()},
        )


def test_one_reversal_per_entry_enforced_by_unique_index(db: Database, posted: tuple) -> None:  # type: ignore[type-arg]
    entry_id, _cash, _alice = posted
    db.transact(lambda s: svc.reverse_entry(s, entry_id))
    with pytest.raises(DBAPIError, match="reverses_entry_id"), db.engine.begin() as c:
        rev = uuid.uuid4()
        c.execute(
            text(
                "INSERT INTO journal_entries (id, effective_date, reverses_entry_id) "
                "VALUES (:id, (now() AT TIME ZONE 'utc')::date, :r)"
            ),
            {"id": rev, "r": entry_id},
        )


def test_reversal_cannot_predate_its_entry(db: Database, posted: tuple) -> None:  # type: ignore[type-arg]
    entry_id, _cash, _alice = posted
    with pytest.raises(IntegrityError, match="is before journal entry"), db.engine.begin() as c:
        c.execute(
            text(
                "INSERT INTO journal_entries (id, effective_date, reverses_entry_id) "
                "SELECT :id, effective_date - 1, id FROM journal_entries WHERE id = :r"
            ),
            {"id": uuid.uuid4(), "r": entry_id},
        )
