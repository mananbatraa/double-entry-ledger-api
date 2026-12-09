"""Pure double-entry rules, including property-based tests of the invariants."""

from __future__ import annotations

import itertools
import uuid

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ledger.domain import (
    MAX_AMOUNT,
    AccountType,
    Direction,
    PostingSpec,
    balance_delta,
    net_by_account,
    reversal_of,
    signed_balance,
    validate_postings,
)
from ledger.errors import UnbalancedEntry, ValidationFailed

A, B, C = (uuid.UUID(int=i) for i in (1, 2, 3))
ACCOUNTS = st.sampled_from([A, B, C])
CURRENCIES = st.sampled_from(["USD", "EUR", "JPY"])
AMOUNTS = st.integers(min_value=1, max_value=10**12)


def p(acct: uuid.UUID, d: str, amount: int, cur: str = "USD") -> PostingSpec:
    return PostingSpec(acct, Direction(d), amount, cur)


@st.composite
def balanced_entries(draw: st.DrawFn) -> list[PostingSpec]:
    """Random entries that balance by construction: each leg is split into postings."""
    out: list[PostingSpec] = []
    for cur in draw(st.lists(CURRENCIES, min_size=1, max_size=3, unique=True)):
        total = draw(AMOUNTS)
        for direction in (Direction.DEBIT, Direction.CREDIT):
            parts = draw(st.integers(1, 3))
            cuts = (
                sorted(draw(st.lists(st.integers(1, total - 1), max_size=parts - 1, unique=True)))
                if total > 1
                else []
            )
            bounds = [0, *cuts, total]
            for lo, hi in itertools.pairwise(bounds):
                out.append(PostingSpec(draw(ACCOUNTS), direction, hi - lo, cur))
    return draw(st.permutations(out))


def test_account_type_normal_balances() -> None:
    assert AccountType.ASSET.normal_balance is Direction.DEBIT
    assert AccountType.EXPENSE.normal_balance is Direction.DEBIT
    for t in (AccountType.LIABILITY, AccountType.EQUITY, AccountType.REVENUE):
        assert t.normal_balance is Direction.CREDIT


def test_signed_balance_follows_normal_side() -> None:
    assert signed_balance(Direction.DEBIT, 100, 30) == 70
    assert signed_balance(Direction.CREDIT, 100, 30) == -70


def test_simple_balanced_entry_passes() -> None:
    items = validate_postings([p(A, "debit", 500), p(B, "credit", 500)])
    assert len(items) == 2


@pytest.mark.parametrize(
    ("postings", "error"),
    [
        ([p(A, "debit", 5)], UnbalancedEntry),
        ([p(A, "debit", 5), p(B, "credit", 4)], UnbalancedEntry),
        ([p(A, "debit", 5, "USD"), p(B, "credit", 5, "EUR")], UnbalancedEntry),
        ([p(A, "debit", 0), p(B, "credit", 0)], ValidationFailed),
        ([p(A, "debit", -5), p(B, "credit", -5)], ValidationFailed),
        ([p(A, "debit", 5, "usd"), p(B, "credit", 5, "usd")], ValidationFailed),
        ([p(A, "debit", MAX_AMOUNT + 1), p(B, "credit", MAX_AMOUNT + 1)], ValidationFailed),
    ],
)
def test_invalid_entries_rejected(postings: list[PostingSpec], error: type[Exception]) -> None:
    with pytest.raises(error):
        validate_postings(postings)


def test_non_integer_amount_rejected() -> None:
    with pytest.raises(ValidationFailed, match="integers"):
        validate_postings(
            [
                PostingSpec(A, Direction.DEBIT, 1.5, "USD"),  # type: ignore[arg-type]
                PostingSpec(B, Direction.CREDIT, 1.5, "USD"),
            ]
        )  # type: ignore[arg-type]


def test_imbalance_reported_per_currency() -> None:
    with pytest.raises(UnbalancedEntry) as info:
        validate_postings(
            [
                p(A, "debit", 7, "USD"),
                p(B, "credit", 5, "USD"),
                p(A, "debit", 1, "EUR"),
                p(B, "credit", 1, "EUR"),
            ]
        )
    assert info.value.extra["imbalance"] == {"USD": 2}


@given(balanced_entries())
def test_constructed_balanced_entries_always_validate(entry: list[PostingSpec]) -> None:
    assert validate_postings(entry) == entry


@given(balanced_entries(), st.integers(min_value=1, max_value=10**6))
def test_perturbing_one_amount_always_unbalances(entry: list[PostingSpec], bump: int) -> None:
    first = entry[0]
    broken = [PostingSpec(first.account_id, first.direction, first.amount + bump, first.currency)]
    with pytest.raises(UnbalancedEntry):
        validate_postings(broken + entry[1:])


@given(balanced_entries())
def test_reversal_is_balanced_and_cancels_out(entry: list[PostingSpec]) -> None:
    rev = reversal_of(entry)
    validate_postings(rev)
    forward = net_by_account(entry)
    backward = net_by_account(rev)
    for acct, (d, c) in forward.items():
        assert backward[acct] == (c, d)


@given(balanced_entries())
def test_net_by_account_preserves_totals(entry: list[PostingSpec]) -> None:
    sums = net_by_account(entry)
    assert sum(d for d, _ in sums.values()) == sum(
        x.amount for x in entry if x.direction is Direction.DEBIT
    )
    assert sum(d for d, _ in sums.values()) == sum(c for _, c in sums.values())


@given(st.sampled_from(list(Direction)), st.sampled_from(list(Direction)), AMOUNTS)
def test_balance_delta_matches_signed_balance(
    normal: Direction, direction: Direction, amount: int
) -> None:
    d, c = (amount, 0) if direction is Direction.DEBIT else (0, amount)
    assert balance_delta(normal, direction, amount) == signed_balance(normal, d, c)
