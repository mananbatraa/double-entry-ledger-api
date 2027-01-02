"""Model-based property test: random operation sequences against Postgres must agree with a
trivial in-memory model, and the ledger invariants must hold after every step."""

from __future__ import annotations

import datetime as dt

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from ledger.db import Database
from ledger.domain import AccountType, Direction, PostingSpec, reversal_of, signed_balance
from ledger.errors import AlreadyReversed, Conflict, InsufficientFunds
from ledger.services import ledger as svc
from tests.conftest import truncate

# (type, allow_negative) for a fixed chart of accounts, all USD.
CHART = [
    (AccountType.ASSET, True),
    (AccountType.ASSET, False),
    (AccountType.LIABILITY, False),
    (AccountType.LIABILITY, False),
    (AccountType.REVENUE, True),
    (AccountType.EXPENSE, False),
]

#: Entry dates are days from today, so the test means the same thing whenever it runs.
DAYS = st.integers(-20, 20)

post_op = st.tuples(
    st.just("post"),
    st.lists(
        st.tuples(st.integers(0, len(CHART) - 1), st.integers(1, 500)), min_size=1, max_size=3
    ),
    st.lists(st.tuples(st.integers(0, len(CHART) - 1), st.integers(0, 2)), min_size=1, max_size=3),
    DAYS,
)
reverse_op = st.tuples(st.just("reverse"), st.integers(0, 50))
ops = st.lists(st.one_of(post_op, post_op, reverse_op), min_size=1, max_size=25)


@pytest.mark.slow
@settings(
    max_examples=60,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
@given(ops)
def test_ledger_matches_model(db: Database, operations: list[tuple]) -> None:  # type: ignore[type-arg]
    truncate(db)
    accounts = [
        db.transact(
            lambda s, i=i, t=t, neg=neg: svc.create_account(
                s, code=f"a{i}", name=f"a{i}", type=t, currency="USD", allow_negative=neg
            )
        )
        for i, (t, neg) in enumerate(CHART)
    ]
    model = {a.id: [0, 0] for a in accounts}  # debit, credit totals
    entries: list[tuple] = []  # type: ignore[type-arg]  # (id, postings, reversed?)
    reversed_ids: set[object] = set()
    today = dt.datetime.now(dt.UTC).date()
    history: list[tuple[dt.date, list[PostingSpec]]] = []  # every posting by effective date
    dates: dict[object, dt.date] = {}  # entry id -> effective date

    def allowed(new: dict[object, list[int]]) -> bool:
        for a in accounts:
            before = signed_balance(a.normal_balance, *model[a.id])
            after = signed_balance(a.normal_balance, *new[a.id])
            if not a.allow_negative and after < 0 and after < before:
                return False
        return True

    for op in operations:
        if op[0] == "post":
            _, debits, credit_targets, day = op
            total = sum(amt for _, amt in debits)
            # Spread the total across the credit legs so the entry balances by construction.
            weights = [w + 1 for _, w in credit_targets]
            shares = [total * w // sum(weights) for w in weights]
            shares[-1] += total - sum(shares)
            postings = [
                PostingSpec(accounts[i].id, Direction.DEBIT, amt, "USD") for i, amt in debits
            ]
            postings += [
                PostingSpec(accounts[i].id, Direction.CREDIT, amt, "USD")
                for (i, _), amt in zip(credit_targets, shares, strict=True)
                if amt > 0
            ]
            if len(postings) < 2:
                continue
            new = {k: list(v) for k, v in model.items()}
            for p in postings:
                new[p.account_id][0 if p.direction is Direction.DEBIT else 1] += p.amount
            on = today + dt.timedelta(days=day)
            try:
                entry = db.transact(
                    lambda s, p=postings, d=on: svc.post_entry(s, postings=p, effective_date=d)
                )
            except InsufficientFunds:
                assert not allowed(new)
                continue
            assert allowed(new)
            model = new
            entries.append((entry.id, postings, False))
            dates[entry.id] = on
            history.append((on, postings))
        else:
            if not entries:
                continue
            entry_id, postings, is_reversal = entries[op[1] % len(entries)]
            new = {k: list(v) for k, v in model.items()}
            for p in postings:
                new[p.account_id][1 if p.direction is Direction.DEBIT else 0] += p.amount
            try:
                rev = db.transact(lambda s, e=entry_id: svc.reverse_entry(s, e))
            except AlreadyReversed:
                assert entry_id in reversed_ids
                continue
            except Conflict:
                assert is_reversal
                continue
            except InsufficientFunds:
                assert not allowed(new)
                continue
            assert entry_id not in reversed_ids
            assert not is_reversal
            assert allowed(new)
            reversed_ids.add(entry_id)
            model = new
            entries.append((rev.id, [], True))
            assert rev.effective_date >= max(today, dates[entry_id])
            history.append((rev.effective_date, reversal_of(postings)))

        with db.session() as s:
            for a in accounts:
                got = svc.get_account(s, a.id)
                assert [got.debit_total, got.credit_total] == model[a.id]
                if not a.allow_negative:
                    assert got.balance >= 0
            assert all(line.balanced for line in svc.trial_balance(s))

    with db.session() as s:
        assert svc.verify_integrity(s).ok
        # Historical balances, on the first, middle and last dates used, are exactly the
        # postings in effect by then; on the last one that is the current balance.
        used = sorted({d for d, _ in history} | {today})
        for as_of in {used[0], used[len(used) // 2], used[-1]}:
            for a in accounts:
                want = [0, 0]
                for d, specs in history:
                    for p in specs:
                        if d <= as_of and p.account_id == a.id:
                            want[0 if p.direction is Direction.DEBIT else 1] += p.amount
                hist = svc.balance_as_of(s, a.id, as_of)
                assert [hist.debit_total, hist.credit_total] == want
                if as_of == used[-1]:
                    assert want == model[a.id]
