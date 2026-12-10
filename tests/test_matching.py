"""The matching algorithm (pure), including properties: a statement produced from the
ledger always matches completely, and pass 2 finds a maximum matching."""

from __future__ import annotations

import datetime as dt
import uuid
from collections import Counter

from hypothesis import given, settings
from hypothesis import strategies as st

from ledger.domain import MatchMethod
from ledger.domain import ReconciliationItemKind as K
from ledger.reconciliation.matching import LedgerLine, MatchItem, match
from ledger.reconciliation.statement import StatementLine

D0 = dt.date(2026, 12, 1)
PERIOD = (D0, D0 + dt.timedelta(days=30))


def day(n: int) -> dt.date:
    return D0 + dt.timedelta(days=n)


def L(seq: int, d: int, amount: int, ref: str | None = None) -> LedgerLine:
    return LedgerLine(uuid.UUID(int=seq), seq, day(d), amount, ref)


def S(line: int, d: int, amount: int, ref: str | None = None) -> StatementLine:
    return StatementLine(line, day(d), amount, ref)


def kinds(items: list[MatchItem]) -> Counter[K]:
    return Counter(i.kind for i in items)


def test_reference_match_ignores_dates_and_amount_date_respects_window() -> None:
    ledger = [L(1, 0, 500, "inv-1"), L(2, 10, 700)]
    stmt = [S(2, 9, 500, "inv-1"), S(3, 13, 700)]
    items = match(stmt, ledger, period=PERIOD, window_days=3)
    assert [(i.kind, i.method) for i in items] == [
        (K.MATCHED, MatchMethod.REFERENCE),
        (K.MATCHED, MatchMethod.AMOUNT_DATE),
    ]


def test_window_boundary() -> None:
    ledger = [L(1, 10, 700)]
    assert kinds(match([S(2, 13, 700)], ledger, period=PERIOD, window_days=3))[K.MATCHED] == 1
    items = match([S(2, 14, 700)], ledger, period=PERIOD, window_days=3)
    assert kinds(items) == Counter({K.STATEMENT_ONLY: 1, K.LEDGER_ONLY: 1})


def test_reference_with_different_amount_is_a_mismatch() -> None:
    items = match([S(2, 1, 990, "inv-9")], [L(1, 1, 1000, "inv-9")], period=PERIOD, window_days=0)
    assert items[0].kind is K.AMOUNT_MISMATCH
    assert items[0].difference == -10


def test_original_and_reversal_sharing_a_reference() -> None:
    ledger = [L(1, 1, 1000, "ord-1"), L(2, 2, -1000, "ord-1")]
    stmt = [S(2, 2, -1000, "ord-1"), S(3, 1, 1000, "ord-1")]
    items = match(stmt, ledger, period=PERIOD, window_days=0)
    assert all(i.kind is K.MATCHED for i in items)
    assert {(i.statement.amount, i.ledger.seq) for i in items if i.statement and i.ledger} == {
        (1000, 1),
        (-1000, 2),
    }


def test_ambiguous_reference_is_settled_by_dates() -> None:
    # Regression found by the property test below: two entries share reference "b" and
    # amount, the statement shows "b" only once (3 days before one entry, 1 day after the
    # other). Picking the closest by reference stole the entry the reference-less line
    # needed; deferring ambiguous groups to the date pass matches both.
    ledger = [L(1, 4, 1, "b"), L(2, 8, 1, "b")]
    stmt = [S(2, 5, 1, "b"), S(3, 4, 1)]
    items = match(stmt, ledger, period=PERIOD, window_days=3)
    assert kinds(items) == Counter({K.MATCHED: 2})


def test_reference_beats_an_unrelated_same_amount_entry() -> None:
    # inv-9 was booked at 1000 but paid 990; an unrelated 990 entry on the same day must
    # not absorb the payment. The reference wins and the difference is surfaced.
    ledger = [L(1, 1, 1000, "inv-9"), L(2, 1, 990)]
    items = match([S(2, 1, 990, "inv-9")], ledger, period=PERIOD, window_days=3)
    assert [(i.kind, i.ledger.seq if i.ledger else None) for i in items] == [
        (K.AMOUNT_MISMATCH, 1),
        (K.LEDGER_ONLY, 2),
    ]


def test_reference_match_for_far_apart_dates_after_date_pass() -> None:
    # Same ref+amount booked twice, statement shows it once, 20 days away from both: the
    # date pass can't place it, so pass 3 pairs it by reference.
    ledger = [L(1, 0, 50, "x"), L(2, 1, 50, "x")]
    items = match([S(2, 21, 50, "x")], ledger, period=PERIOD, window_days=3)
    assert kinds(items) == Counter({K.MATCHED: 1, K.LEDGER_ONLY: 1})
    assert next(i for i in items if i.kind is K.MATCHED).method is MatchMethod.REFERENCE


def test_unmatched_ledger_lines_outside_the_period_are_not_reported() -> None:
    ledger = [L(1, -2, 300), L(2, 31, 400), L(3, 5, 500)]
    items = match([S(2, 0, 300)], ledger, period=PERIOD, window_days=3)
    # The line two days before the period matched across the boundary; the one after the
    # period is next statement's business; the one inside is reported.
    assert kinds(items) == Counter({K.MATCHED: 1, K.LEDGER_ONLY: 1})
    assert next(i for i in items if i.kind is K.LEDGER_ONLY).ledger == ledger[2]


def test_greedy_takes_the_earliest_usable_entry() -> None:
    # Window 2. Statement days 2 and 4, entries days 0 and 3. "Closest date first" would
    # give day 2 -> day 3 and strand day 4 (day 0 is 4 away). Taking the earliest entry
    # still in the window (day 2 -> day 0) leaves day 3 for day 4: both match.
    items = match(
        [S(2, 2, 100), S(3, 4, 100)], [L(1, 0, 100), L(2, 3, 100)], period=PERIOD, window_days=2
    )
    assert kinds(items) == Counter({K.MATCHED: 2})


def test_items_are_ordered_by_date() -> None:
    items = match([S(2, 5, 1), S(3, 1, 2)], [L(1, 3, 9)], period=PERIOD, window_days=0)
    dates = [(i.statement or i.ledger).date for i in items]  # type: ignore[union-attr]
    assert dates == sorted(dates)


# --------------------------------------------------------------------------- properties

amounts = st.integers(min_value=-5, max_value=5).filter(bool)  # few values -> many collisions


@st.composite
def ledger_and_derived_statement(
    draw: st.DrawFn,
) -> tuple[list[LedgerLine], list[StatementLine], int]:
    window = draw(st.integers(min_value=0, max_value=4))
    n = draw(st.integers(min_value=0, max_value=25))
    ledger = [
        L(
            i + 1,
            draw(st.integers(min_value=window, max_value=30 - window)),
            draw(amounts),
            draw(st.one_of(st.none(), st.sampled_from(["a", "b", "c"]))),
        )
        for i in range(n)
    ]
    stmt = []
    for i, line in enumerate(draw(st.permutations(ledger))):
        shift = draw(st.integers(min_value=-window, max_value=window))
        keep_ref = draw(st.booleans())
        stmt.append(
            StatementLine(
                i + 2,
                line.date + dt.timedelta(days=shift),
                line.amount,
                line.external_ref if keep_ref else None,
            )
        )
    return ledger, stmt, window


@settings(max_examples=300, deadline=None)
@given(ledger_and_derived_statement())
def test_statement_derived_from_ledger_matches_completely(
    case: tuple[list[LedgerLine], list[StatementLine], int],
) -> None:
    ledger, stmt, window = case
    items = match(stmt, ledger, period=PERIOD, window_days=window)
    assert kinds(items) == Counter({K.MATCHED: len(ledger)}) if ledger else items == []


def _max_matching(stmt: list[StatementLine], ledger: list[LedgerLine], window: int) -> int:
    """Brute-force reference: maximum bipartite matching (Kuhn's augmenting paths) on the
    amount + date-window compatibility graph."""
    adj = [
        [
            j
            for j, x in enumerate(ledger)
            if x.amount == s.amount and abs((x.date - s.date).days) <= window
        ]
        for s in stmt
    ]
    owner: dict[int, int] = {}

    def augment(i: int, seen: set[int]) -> bool:
        for j in adj[i]:
            if j in seen:
                continue
            seen.add(j)
            if j not in owner or augment(owner[j], seen):
                owner[j] = i
                return True
        return False

    return sum(augment(i, set()) for i in range(len(stmt)))


@settings(max_examples=300, deadline=None)
@given(
    st.lists(st.tuples(st.integers(0, 20), st.integers(1, 3)), max_size=12),
    st.lists(st.tuples(st.integers(0, 20), st.integers(1, 3)), max_size=12),
    st.integers(0, 4),
)
def test_amount_date_pass_is_a_maximum_matching(
    s_raw: list[tuple[int, int]], l_raw: list[tuple[int, int]], window: int
) -> None:
    stmt = [S(i + 2, d, a) for i, (d, a) in enumerate(s_raw)]
    ledger = [L(i + 1, d, a) for i, (d, a) in enumerate(l_raw)]
    items = match(stmt, ledger, period=(day(0), day(20)), window_days=window)
    matched = [i for i in items if i.kind is K.MATCHED]
    assert len(matched) == _max_matching(stmt, ledger, window)
    # Accounting identity: every statement line and every in-period entry appears once.
    assert sorted(i.statement.line_no for i in items if i.statement) == [s.line_no for s in stmt]
    seen = [i.ledger.seq for i in items if i.ledger]
    assert len(seen) == len(set(seen)) == len(ledger)
    for i in matched:
        assert i.statement is not None
        assert i.ledger is not None
        assert i.statement.amount == i.ledger.amount
        assert abs((i.statement.date - i.ledger.date).days) <= window
