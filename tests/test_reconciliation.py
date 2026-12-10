"""Reconciliation against a real Postgres: service, persistence guards, API, webhook."""

from __future__ import annotations

import csv
import datetime as dt
import io
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from ledger.api.schemas import ReconciliationOut
from ledger.db import Database
from ledger.domain import AccountType, Direction, PostingSpec, ReconciliationStatus
from ledger.errors import NotFound, ValidationFailed
from ledger.reconciliation import service as rec
from ledger.reconciliation.statement import StatementError
from ledger.services import ledger as svc
from ledger.webhooks import service as wh
from ledger.webhooks.payloads import reconciliation_payload
from tests.conftest import Factory, truncate

D, C = Direction.DEBIT, Direction.CREDIT
DEC = dt.date(2026, 12, 1)


def day(n: int) -> dt.date:
    return DEC + dt.timedelta(days=n)


class Bank:
    """A bank asset account and an equity counterpart, with helpers to book movements."""

    def __init__(self, db: Database, factory: Factory) -> None:
        self.db = db
        self.cash = factory.account(
            f"assets:bank:{uuid.uuid4().hex[:6]}", type=AccountType.ASSET, allow_negative=True
        )
        self.other = factory.account(
            f"equity:{uuid.uuid4().hex[:6]}", type=AccountType.EQUITY, allow_negative=True
        )

    def book(self, amount: int, on: dt.date, ref: str | None = None) -> uuid.UUID:
        """Positive = money into the bank account (debit cash)."""
        cash_dir = D if amount > 0 else C
        entry = self.db.transact(
            lambda s: svc.post_entry(
                s,
                postings=[
                    PostingSpec(self.cash.id, cash_dir, abs(amount), "USD"),
                    PostingSpec(self.other.id, cash_dir.opposite(), abs(amount), "USD"),
                ],
                external_ref=ref,
                effective_date=on,
            )
        )
        return entry.id

    def reconcile(self, csv_text: str, **kw: Any) -> Any:
        return self.db.transact(
            lambda s: rec.reconcile_csv(s, self.cash.id, csv_text.encode(), **kw)
        )


def statement(*rows: tuple[dt.date, str, str | None]) -> str:
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["date", "amount", "reference", "description"])
    for d, amount, ref in rows:
        w.writerow([d.isoformat(), amount, ref or "", "line"])
    return out.getvalue()


@pytest.fixture
def bank(db: Database, factory: Factory) -> Bank:
    return Bank(db, factory)


def items(db: Database, run_id: uuid.UUID) -> list[Any]:
    with db.session() as s:
        return rec.list_items(s, run_id, limit=1000)


def test_full_match_with_balances(bank: Bank, db: Database) -> None:
    bank.book(10_000, day(-5))  # before the period: opening balance
    bank.book(2_500, day(1), "dep-1")
    bank.book(-1_200, day(3))
    bank.book(-300, day(9), "fee-dec")
    run = bank.reconcile(
        statement(
            (day(2), "25.00", "dep-1"),  # reference match, a day later
            (day(4), "-12.00", None),  # amount/date match
            (day(9), "-3.00", "fee-dec"),
        ),
        statement_opening_balance=10_000,
        statement_closing_balance=11_000,
    )
    assert run.status is ReconciliationStatus.RECONCILED
    assert (run.matched, run.amount_mismatches, run.statement_only, run.ledger_only) == (3, 0, 0, 0)
    assert run.period_start == day(2)
    assert run.period_end == day(9)
    # The day(1) deposit precedes the period start in the ledger, but the bank cleared it
    # inside the period: the raw opening includes it, the adjusted one does not.
    assert run.ledger_opening_balance == 12_500
    assert run.adjusted_opening_balance == 10_000
    assert run.adjusted_closing_balance == run.ledger_closing_balance == 11_000
    assert run.statement_total == 2_500 - 1_200 - 300
    assert [i.method.value for i in items(db, run.id)] == ["reference", "amount_date", "reference"]


def test_period_and_opening_balance(bank: Bank) -> None:
    bank.book(10_000, day(-5))
    bank.book(2_500, day(1), "dep-1")
    run = bank.reconcile(
        statement((day(1), "25.00", "dep-1")),
        period_start=day(0),
        period_end=day(30),
        statement_opening_balance=10_000,
        statement_closing_balance=12_500,
    )
    assert run.status is ReconciliationStatus.RECONCILED
    assert run.ledger_opening_balance == 10_000
    assert run.ledger_closing_balance == 12_500
    assert run.ledger_total == 2_500


def test_exceptions_are_recorded(bank: Bank, db: Database) -> None:
    bank.book(5_000, day(1), "inv-1")
    missing = bank.book(700, day(4))
    run = bank.reconcile(
        statement(
            (day(1), "49.00", "inv-1"),  # short-paid
            (day(5), "-15.00", None),  # bank fee the ledger doesn't know
            (day(6), "1.00", None),
        ),
        statement_closing_balance=3_500,
    )
    assert run.status is ReconciliationStatus.EXCEPTIONS
    assert (run.matched, run.amount_mismatches, run.statement_only, run.ledger_only) == (0, 1, 2, 1)
    got = {(i.kind.value, i.difference) for i in items(db, run.id)}
    assert got == {
        ("amount_mismatch", -100),
        ("statement_only", None),
        ("ledger_only", None),
    }
    assert next(i for i in items(db, run.id) if i.kind.value == "ledger_only").entry_id == missing
    assert run.ledger_closing_balance == 5_700
    assert ReconciliationOut.of(run).closing_difference == 3_500 - 5_700


def test_balance_disagreement_alone_is_an_exception(bank: Bank) -> None:
    bank.book(100, day(1))
    run = bank.reconcile(statement((day(1), "1.00", None)), statement_closing_balance=99)
    assert run.matched == 1
    assert run.status is ReconciliationStatus.EXCEPTIONS


def test_ledger_sign_follows_normal_balance(db: Database, factory: Factory) -> None:
    """A customer wallet (credit-normal liability) statement reads top-ups as positive."""
    cash = factory.account("assets:cash", type=AccountType.ASSET)
    wallet = factory.account("liabilities:alice", type=AccountType.LIABILITY)
    db.transact(
        lambda s: svc.post_entry(
            s,
            postings=[PostingSpec(cash.id, D, 900, "USD"), PostingSpec(wallet.id, C, 900, "USD")],
            effective_date=day(1),
        )
    )
    run = db.transact(
        lambda s: rec.reconcile_csv(s, wallet.id, statement((day(1), "9.00", None)).encode())
    )
    assert run.status is ReconciliationStatus.RECONCILED


def test_entries_netting_to_zero_on_the_account_are_skipped(bank: Bank, db: Database) -> None:
    db.transact(
        lambda s: svc.post_entry(
            s,
            postings=[
                PostingSpec(bank.cash.id, D, 500, "USD"),
                PostingSpec(bank.cash.id, C, 500, "USD"),
                PostingSpec(bank.other.id, D, 1, "USD"),
                PostingSpec(bank.other.id, C, 1, "USD"),
            ],
            effective_date=day(1),
        )
    )
    bank.book(200, day(1))
    run = bank.reconcile(statement((day(1), "2.00", None)))
    assert run.status is ReconciliationStatus.RECONCILED


def test_drift_across_the_period_boundary(bank: Bank) -> None:
    bank.book(400, day(-2))  # booked before the period, cleared by the bank on day 0
    bank.book(600, day(12))  # after the period: next statement
    run = bank.reconcile(statement((day(0), "4.00", None)), period_end=day(10))
    assert (run.matched, run.ledger_only) == (1, 0)


def test_validation_errors(bank: Bank, db: Database) -> None:
    with pytest.raises(StatementError) as info:
        bank.reconcile("date,amount\n2026-12-01,abc\n")
    assert info.value.extra["errors"][0]["line"] == 2
    with pytest.raises(ValidationFailed, match="outside the period"):
        bank.reconcile(statement((day(5), "1.00", None)), period_start=day(6), period_end=day(9))
    with pytest.raises(ValidationFailed, match="date window"):
        bank.reconcile(statement((day(5), "1.00", None)), window_days=99)
    with pytest.raises(ValidationFailed, match="UTF-8"):
        db.transact(lambda s: rec.reconcile_csv(s, bank.cash.id, b"date,amount\n\xff"))
    with pytest.raises(NotFound):
        db.transact(lambda s: rec.reconcile_csv(s, uuid.uuid4(), b"date,amount\n"))


def test_runs_and_items_are_append_only(bank: Bank, db: Database) -> None:
    bank.book(100, day(1))
    run = bank.reconcile(statement((day(1), "1.00", None)))
    for sql in (
        "UPDATE reconciliation_runs SET matched = 0",
        "DELETE FROM reconciliation_runs",
        "UPDATE reconciliation_items SET kind = 'ledger_only'",
        "DELETE FROM reconciliation_items",
    ):
        with pytest.raises(DBAPIError, match="append-only"), db.engine.begin() as c:
            c.execute(text(sql))
    assert items(db, run.id)[0].kind.value == "matched"


def test_item_shape_constraint(bank: Bank, db: Database) -> None:
    bank.book(100, day(1))
    run = bank.reconcile(statement((day(1), "1.00", None)))
    with pytest.raises(DBAPIError, match="ck_reconciliation_items_shape"), db.engine.begin() as c:
        c.execute(
            text(
                "INSERT INTO reconciliation_items (run_id, position, kind) "
                "VALUES (:r, 99, 'matched')"
            ),
            {"r": run.id},
        )


def test_completed_webhook_event(bank: Bank, db: Database) -> None:
    bank.book(100, day(1))
    run = bank.reconcile(statement((day(1), "1.00", None)))
    with db.session() as s:
        events = wh.list_events(s, limit=10, type="reconciliation.completed")
        assert [e.payload["id"] for e in events] == [str(run.id)]
        assert events[0].payload["status"] == "reconciled"
        stored = rec.get_run(s, run.id)
        assert reconciliation_payload(stored) == ReconciliationOut.of(stored).model_dump(
            mode="json"
        )


# --------------------------------------------------------------------------- property


@settings(
    max_examples=25,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
@given(
    movements=st.lists(
        st.tuples(
            st.integers(min_value=0, max_value=20),
            st.integers(min_value=-3, max_value=3).filter(bool),
            st.booleans(),
        ),
        min_size=1,
        max_size=15,
    ),
    window=st.integers(min_value=0, max_value=3),
    data=st.data(),
)
def test_statement_generated_from_the_ledger_reconciles(
    db: Database,
    movements: list[tuple[int, int, bool]],
    window: int,
    data: st.DataObject,
) -> None:
    """End to end through Postgres: export the ledger as a bank would print it (dates
    jittered within the window, some references dropped, shuffled) and it reconciles,
    stated balances included."""
    truncate(db)
    bank = Bank(db, Factory(db))
    booked: list[tuple[dt.date, int, str | None]] = []
    for n, (d, units, with_ref) in enumerate(movements):
        ref = f"r{n}" if with_ref else None
        on = day(d + window)
        bank.book(units * 100, on, ref)
        booked.append((on, units * 100, ref))
    rows = []
    for on, amount, ref in data.draw(st.permutations(booked)):
        shift = data.draw(st.integers(min_value=-window, max_value=window))
        keep = data.draw(st.booleans())
        rows.append((on + dt.timedelta(days=shift), f"{amount / 100:.2f}", ref if keep else None))
    # Every movement is on this statement, so the bank's opening balance is 0 and its
    # closing balance the sum; the ledger's raw balances differ by whatever drifted across
    # the period boundary, which the adjusted balances must account for.
    run = bank.reconcile(
        statement(*rows),
        window_days=window,
        statement_opening_balance=0,
        statement_closing_balance=sum(a for _, a, _ in booked),
    )
    assert run.matched == len(booked), items(db, run.id)
    assert run.status is ReconciliationStatus.RECONCILED


# --------------------------------------------------------------------------- API


def _upload(
    client: TestClient,
    account_id: str,
    body: str,
    headers: dict[str, str] | None = None,
    **form: Any,
) -> Any:
    return client.post(
        f"/v1/accounts/{account_id}/reconciliations",
        files={"statement": ("dec.csv", body.encode(), "text/csv")},
        data={k: str(v) for k, v in form.items()},
        headers=headers or {},
    )


def test_api_flow(client: TestClient, bank: Bank) -> None:
    bank.book(5_000, day(1), "inv-1")
    bank.book(700, day(4))
    body = statement((day(1), "50.00", "inv-1"), (day(5), "-15.00", None))
    r = _upload(client, str(bank.cash.id), body, date_window_days=2, closing_balance=3_500)
    assert r.status_code == 201, r.text
    run = r.json()
    assert run["status"] == "exceptions"
    assert run["statement_filename"] == "dec.csv"
    assert run["date_window_days"] == 2
    assert run["closing_difference"] == 3_500 - 5_700

    assert client.get(f"/v1/reconciliations/{run['id']}").json() == run
    listed = client.get(f"/v1/accounts/{bank.cash.id}/reconciliations").json()
    assert [x["id"] for x in listed["data"]] == [run["id"]]

    all_items = client.get(f"/v1/reconciliations/{run['id']}/items").json()["data"]
    assert [i["kind"] for i in all_items] == ["matched", "ledger_only", "statement_only"]
    assert all_items[0]["statement"]["reference"] == "inv-1"
    assert all_items[0]["ledger"]["amount"] == 5_000
    exc = client.get(
        f"/v1/reconciliations/{run['id']}/items",
        params={"kind": ["statement_only", "amount_mismatch"]},
    ).json()["data"]
    assert [i["kind"] for i in exc] == ["statement_only"]

    page = client.get(f"/v1/reconciliations/{run['id']}/items", params={"limit": 2}).json()
    rest = client.get(
        f"/v1/reconciliations/{run['id']}/items", params={"cursor": page["next_cursor"]}
    ).json()
    assert [i["position"] for i in page["data"] + rest["data"]] == [1, 2, 3]

    report = client.get(f"/v1/reconciliations/{run['id']}/report.csv")
    assert report.headers["content-type"].startswith("text/csv")
    rows = list(csv.DictReader(io.StringIO(report.text)))
    assert [r["kind"] for r in rows] == ["matched", "ledger_only", "statement_only"]
    assert rows[2]["statement_amount"] == "-1500"
    only_exc = client.get(
        f"/v1/reconciliations/{run['id']}/report.csv", params={"exceptions_only": "true"}
    )
    assert len(list(csv.DictReader(io.StringIO(only_exc.text)))) == 2


def test_api_idempotent_upload(client: TestClient, bank: Bank) -> None:
    bank.book(100, day(1))
    body = statement((day(1), "1.00", None))
    key = {"Idempotency-Key": uuid.uuid4().hex}
    first = _upload(client, str(bank.cash.id), body, key)
    again = _upload(client, str(bank.cash.id), body, key)
    assert again.status_code == 201
    assert again.headers["Idempotent-Replayed"] == "true"
    assert again.json()["id"] == first.json()["id"]
    changed = _upload(client, str(bank.cash.id), statement((day(1), "2.00", None)), key)
    assert changed.status_code == 422
    assert changed.json()["type"].endswith("idempotency_key_reused")
    # Without a key every upload is a new run.
    assert _upload(client, str(bank.cash.id), body).json()["id"] != first.json()["id"]


def test_api_errors(client: TestClient, bank: Bank, settings: Any) -> None:
    bad = _upload(client, str(bank.cash.id), "date,amount\n2026-12-01,1.001\n")
    assert bad.status_code == 422
    assert bad.json()["type"].endswith("invalid_statement")
    assert bad.json()["extra"]["errors"][0]["line"] == 2
    assert _upload(client, str(uuid.uuid4()), "date,amount\n2026-12-01,1\n").status_code == 404
    assert _upload(client, str(bank.cash.id), " ").status_code == 422
    assert (
        _upload(client, str(bank.cash.id), statement((day(1), "1", None)), date_window_days=40)
    ).status_code == 422
    assert client.get(f"/v1/reconciliations/{uuid.uuid4()}").status_code == 404
    too_big = "date,amount\n" + "2026-12-01,1.00\n" * (settings.reconciliation_max_bytes // 15)
    r = _upload(client, str(bank.cash.id), too_big)
    assert r.status_code == 422
    assert "larger than" in r.json()["detail"]


def test_api_list_paginates_newest_first(client: TestClient, bank: Bank) -> None:
    bank.book(100, day(1))
    ids = [
        _upload(client, str(bank.cash.id), statement((day(1), "1.00", None))).json()["id"]
        for _ in range(3)
    ]
    url = f"/v1/accounts/{bank.cash.id}/reconciliations"
    page = client.get(url, params={"limit": 2}).json()
    rest = client.get(url, params={"cursor": page["next_cursor"]}).json()
    assert [x["id"] for x in page["data"] + rest["data"]] == ids[::-1]
    assert rest["next_cursor"] is None
