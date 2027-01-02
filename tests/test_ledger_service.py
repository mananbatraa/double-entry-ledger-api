"""Ledger service behaviour against a real Postgres."""

from __future__ import annotations

import datetime as dt
import uuid

import pytest

from ledger.db import Database
from ledger.domain import AccountType, Direction, PostingSpec
from ledger.errors import (
    AlreadyReversed,
    Conflict,
    CurrencyMismatch,
    InsufficientFunds,
    NotFound,
    UnbalancedEntry,
    ValidationFailed,
)
from ledger.services import ledger as svc
from tests.conftest import Factory

D, C = Direction.DEBIT, Direction.CREDIT


def fund(db: Database, cash_id: uuid.UUID, wallet_id: uuid.UUID, amount: int) -> None:
    """Customer deposit: cash (asset) up, wallet (liability) up."""
    db.transact(
        lambda s: svc.post_entry(
            s,
            postings=[
                PostingSpec(cash_id, D, amount, "USD"),
                PostingSpec(wallet_id, C, amount, "USD"),
            ],
            description="deposit",
        )
    )


def test_create_account_derives_normal_balance(factory: Factory) -> None:
    cash = factory.account("assets:cash", type=AccountType.ASSET)
    wallet = factory.account("liabilities:alice", type=AccountType.LIABILITY)
    assert cash.normal_balance is D
    assert wallet.normal_balance is C
    assert cash.balance == wallet.balance == 0
    assert cash.version == 0


def test_duplicate_account_code_conflicts(factory: Factory) -> None:
    factory.account("dup")
    with pytest.raises(Conflict):
        factory.account("dup")


def test_invalid_currency_rejected(factory: Factory) -> None:
    with pytest.raises(ValidationFailed):
        factory.account("bad", currency="usd")


def test_post_entry_moves_balances(db: Database, factory: Factory) -> None:
    cash = factory.account("cash", type=AccountType.ASSET)
    alice = factory.account("alice")
    fund(db, cash.id, alice.id, 10_00)
    cash, alice = factory.reload(cash), factory.reload(alice)
    assert cash.balance == 10_00
    assert cash.debit_total == 10_00
    assert alice.balance == 10_00
    assert alice.credit_total == 10_00
    assert cash.version == alice.version == 1


def test_multi_leg_multi_currency_entry(db: Database, factory: Factory) -> None:
    usd_cash = factory.account("usd-cash", type=AccountType.ASSET)
    eur_cash = factory.account(
        "eur-cash", type=AccountType.ASSET, currency="EUR", allow_negative=True
    )
    fx_usd = factory.account("fx-usd", type=AccountType.EQUITY, allow_negative=True)
    fx_eur = factory.account("fx-eur", type=AccountType.EQUITY, currency="EUR", allow_negative=True)
    entry = db.transact(
        lambda s: svc.post_entry(
            s,
            postings=[
                PostingSpec(usd_cash.id, D, 110, "USD"),
                PostingSpec(fx_usd.id, C, 110, "USD"),
                PostingSpec(fx_eur.id, D, 100, "EUR"),
                PostingSpec(eur_cash.id, C, 100, "EUR"),
            ],
            description="fx",
        )
    )
    assert len(entry.postings) == 4
    assert [p.seq for p in entry.postings] == sorted(p.seq for p in entry.postings)
    assert factory.reload(fx_eur).balance == -100


def test_unbalanced_entry_rejected_and_nothing_written(db: Database, factory: Factory) -> None:
    a, b = factory.account(), factory.account()
    with pytest.raises(UnbalancedEntry):
        db.transact(
            lambda s: svc.post_entry(
                s, postings=[PostingSpec(a.id, D, 5, "USD"), PostingSpec(b.id, C, 4, "USD")]
            )
        )
    with db.session() as s:
        assert svc.list_entries(s, limit=10) == []


def test_currency_mismatch(db: Database, factory: Factory) -> None:
    usd = factory.account(allow_negative=True)
    eur = factory.account(currency="EUR")
    with pytest.raises(CurrencyMismatch):
        db.transact(
            lambda s: svc.post_entry(
                s, postings=[PostingSpec(usd.id, D, 5, "EUR"), PostingSpec(eur.id, C, 5, "EUR")]
            )
        )


def test_unknown_account(db: Database, factory: Factory) -> None:
    a = factory.account()
    ghost = uuid.uuid4()
    with pytest.raises(NotFound) as info:
        db.transact(
            lambda s: svc.post_entry(
                s, postings=[PostingSpec(a.id, C, 5, "USD"), PostingSpec(ghost, D, 5, "USD")]
            )
        )
    assert info.value.extra["accounts"] == [str(ghost)]


def test_overdraft_rejected_unless_allowed(db: Database, factory: Factory) -> None:
    cash = factory.account(type=AccountType.ASSET)
    alice, bob = factory.account(), factory.account()
    fund(db, cash.id, alice.id, 100)
    with pytest.raises(InsufficientFunds) as info:
        db.transact(
            lambda s: svc.transfer(s, source_id=alice.id, destination_id=bob.id, amount=101)
        )
    assert info.value.extra["balance"] == 100
    db.transact(lambda s: svc.transfer(s, source_id=alice.id, destination_id=bob.id, amount=100))
    assert factory.reload(alice).balance == 0
    assert factory.reload(bob).balance == 100

    overdraft = factory.account(allow_negative=True)
    db.transact(lambda s: svc.transfer(s, source_id=overdraft.id, destination_id=bob.id, amount=50))
    assert factory.reload(overdraft).balance == -50


def test_transfer_requires_matching_normal_sides(db: Database, factory: Factory) -> None:
    cash = factory.account(type=AccountType.ASSET)
    alice = factory.account()
    with pytest.raises(ValidationFailed, match="explicit directions"):
        db.transact(lambda s: svc.transfer(s, source_id=cash.id, destination_id=alice.id, amount=1))
    with pytest.raises(ValidationFailed, match="differ"):
        db.transact(
            lambda s: svc.transfer(s, source_id=alice.id, destination_id=alice.id, amount=1)
        )


def test_reversal_restores_balances(db: Database, factory: Factory) -> None:
    cash = factory.account(type=AccountType.ASSET)
    alice = factory.account()
    entry = db.transact(
        lambda s: svc.post_entry(
            s,
            postings=[PostingSpec(cash.id, D, 70, "USD"), PostingSpec(alice.id, C, 70, "USD")],
            external_ref="dep-1",
        )
    )
    rev = db.transact(lambda s: svc.reverse_entry(s, entry.id))
    assert rev.reverses_entry_id == entry.id
    assert rev.external_ref == "dep-1"
    assert {(p.account_id, p.direction) for p in rev.postings} == {(cash.id, C), (alice.id, D)}
    assert factory.reload(cash).balance == 0
    assert factory.reload(alice).balance == 0
    assert factory.reload(alice).version == 2

    with pytest.raises(AlreadyReversed):
        db.transact(lambda s: svc.reverse_entry(s, entry.id))
    with pytest.raises(Conflict, match="cannot itself be reversed"):
        db.transact(lambda s: svc.reverse_entry(s, rev.id))
    with pytest.raises(NotFound):
        db.transact(lambda s: svc.reverse_entry(s, uuid.uuid4()))


def test_reversal_respects_overdraft(db: Database, factory: Factory) -> None:
    cash = factory.account(type=AccountType.ASSET)
    alice, bob = factory.account(), factory.account()
    dep = db.transact(
        lambda s: svc.post_entry(
            s, postings=[PostingSpec(cash.id, D, 50, "USD"), PostingSpec(alice.id, C, 50, "USD")]
        )
    )
    db.transact(lambda s: svc.transfer(s, source_id=alice.id, destination_id=bob.id, amount=50))
    with pytest.raises(InsufficientFunds):
        db.transact(lambda s: svc.reverse_entry(s, dep.id))


def test_reversing_a_future_entry_waits_for_its_date(db: Database, factory: Factory) -> None:
    """Dated today, the reversal would take the money out weeks before it arrived, and the
    balance as of any day in between would be negative on a no-overdraft account."""
    cash, alice = factory.account(type=AccountType.ASSET), factory.account()
    due = dt.datetime.now(dt.UTC).date() + dt.timedelta(days=30)
    entry = db.transact(
        lambda s: svc.post_entry(
            s,
            postings=[PostingSpec(cash.id, D, 70, "USD"), PostingSpec(alice.id, C, 70, "USD")],
            effective_date=due,
        )
    )
    rev = db.transact(lambda s: svc.reverse_entry(s, entry.id))
    assert rev.effective_date == due
    with db.session() as s:
        for days in (-29, -1, 0, 1):
            as_of = due + dt.timedelta(days=days)
            assert svc.balance_as_of(s, alice.id, as_of).balance == 0


def test_reversal_date_defaults_to_today_and_cannot_predate_the_entry(
    db: Database, factory: Factory
) -> None:
    cash, alice = factory.account(type=AccountType.ASSET), factory.account()
    day = dt.date(2026, 12, 10)

    def post() -> uuid.UUID:
        legs = [PostingSpec(cash.id, D, 70, "USD"), PostingSpec(alice.id, C, 70, "USD")]
        return db.transact(lambda s: svc.post_entry(s, postings=legs, effective_date=day)).id

    first, second = post(), post()
    before = dt.datetime.now(dt.UTC).date()
    rev = db.transact(lambda s: svc.reverse_entry(s, first))
    assert before <= rev.effective_date <= dt.datetime.now(dt.UTC).date()

    with pytest.raises(ValidationFailed, match="before the entry it reverses") as err:
        db.transact(
            lambda s: svc.reverse_entry(s, second, effective_date=day - dt.timedelta(days=1))
        )
    assert err.value.extra == {"original_effective_date": "2026-12-10"}
    # The same day is fine: that voids the entry as if it never happened.
    same_day = db.transact(lambda s: svc.reverse_entry(s, second, effective_date=day))
    assert same_day.effective_date == day


def test_balance_as_of_uses_effective_date(db: Database, factory: Factory) -> None:
    cash = factory.account(type=AccountType.ASSET)
    alice = factory.account()
    for day, amount in ((1, 100), (5, 20), (9, 3)):
        db.transact(
            lambda s, day=day, amount=amount: svc.post_entry(
                s,
                postings=[
                    PostingSpec(cash.id, D, amount, "USD"),
                    PostingSpec(alice.id, C, amount, "USD"),
                ],
                effective_date=dt.date(2026, 12, day),
            )
        )
    with db.session() as s:
        assert svc.balance_as_of(s, alice.id, dt.date(2026, 11, 30)).balance == 0
        assert svc.balance_as_of(s, alice.id, dt.date(2026, 12, 5)).balance == 120
        b = svc.balance_as_of(s, cash.id, dt.date(2026, 12, 31))
        assert (b.balance, b.debit_total, b.credit_total) == (123, 123, 0)


def test_list_entries_filters_and_pages(db: Database, factory: Factory) -> None:
    cash = factory.account(type=AccountType.ASSET)
    alice, bob = factory.account(), factory.account()
    fund(db, cash.id, alice.id, 10)
    fund(db, cash.id, bob.id, 10)
    db.transact(
        lambda s: svc.transfer(
            s, source_id=alice.id, destination_id=bob.id, amount=1, external_ref="t-1"
        )
    )
    with db.session() as s:
        all_entries = svc.list_entries(s, limit=10)
        assert len(all_entries) == 3
        assert [e.seq for e in all_entries] == sorted(e.seq for e in all_entries)
        assert len(svc.list_entries(s, limit=10, account_id=alice.id)) == 2
        assert len(svc.list_entries(s, limit=10, external_ref="t-1")) == 1
        page2 = svc.list_entries(s, limit=10, after_seq=all_entries[0].seq)
        assert [e.id for e in page2] == [e.id for e in all_entries[1:]]
        postings = svc.list_postings(s, alice.id, limit=10)
        assert [p.direction for p in postings] == [C, D]
        with pytest.raises(NotFound):
            svc.list_postings(s, uuid.uuid4(), limit=1)


def test_trial_balance_and_integrity(db: Database, factory: Factory) -> None:
    cash = factory.account(type=AccountType.ASSET)
    alice = factory.account()
    factory.account(currency="EUR")
    fund(db, cash.id, alice.id, 999)
    with db.session() as s:
        lines = svc.trial_balance(s)
        assert [(x.currency, x.debit_total, x.credit_total) for x in lines] == [
            ("EUR", 0, 0),
            ("USD", 999, 999),
        ]
        assert all(x.balanced for x in lines)
        report = svc.verify_integrity(s)
        assert report.ok
        assert report.accounts_checked == 3


def test_integrity_detects_drift(db: Database, factory: Factory) -> None:
    from sqlalchemy import text

    cash = factory.account(type=AccountType.ASSET)
    alice = factory.account()
    fund(db, cash.id, alice.id, 5)
    with db.engine.begin() as c:  # simulate corruption of the cached balance
        c.execute(text("UPDATE accounts SET credit_total = 6 WHERE id = :id"), {"id": alice.id})
    with db.session() as s:
        report = svc.verify_integrity(s)
    assert not report.ok
    assert report.drifted_accounts[0]["computed"] == [0, 5]


def test_account_lookup(db: Database, factory: Factory) -> None:
    a = factory.account("customer:1:wallet")
    with db.session() as s:
        assert svc.get_account_by_code(s, "customer:1:wallet").id == a.id
        with pytest.raises(NotFound):
            svc.get_account_by_code(s, "nope")
        with pytest.raises(NotFound):
            svc.get_account(s, uuid.uuid4())
        with pytest.raises(NotFound):
            svc.get_entry(s, uuid.uuid4())
