"""Authorization holds: reserve, capture, void, expire. Reserved money can be spent by its
own capture and by nothing else, and every hold ends exactly once."""

from __future__ import annotations

import datetime as dt
import random
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given
from hypothesis import settings as hsettings
from hypothesis import strategies as st
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from ledger import cli, metrics
from ledger.api.app import create_app
from ledger.api.schemas import HoldOut
from ledger.config import Settings, get_settings
from ledger.db import Database
from ledger.domain import AccountType, Direction, HoldStatus, PostingSpec
from ledger.errors import (
    CurrencyMismatch,
    HoldExpired,
    HoldNotPending,
    InsufficientFunds,
    LedgerError,
    NotFound,
    ValidationFailed,
)
from ledger.models import Account, Hold, WebhookEvent
from ledger.services import hold_release
from ledger.services import holds as svc
from ledger.services import ledger as core
from tests.conftest import Factory, bearer, make_key, truncate

DAY = dt.timedelta(days=1)
INSTANT = dt.timedelta(microseconds=1)  # expired by the time anything looks at it


def fund(db: Database, factory: Factory, account: Account, amount: int) -> None:
    cash = factory.account(type=AccountType.ASSET, allow_negative=True)
    db.transact(
        lambda s: core.post_entry(
            s,
            postings=[
                PostingSpec(cash.id, Direction.DEBIT, amount, "USD"),
                PostingSpec(account.id, Direction.CREDIT, amount, "USD"),
            ],
        )
    )


@pytest.fixture
def alice(db: Database, factory: Factory) -> Account:
    account = factory.account("alice")
    fund(db, factory, account, 1_000)
    return account


@pytest.fixture
def shop(factory: Factory) -> Account:
    return factory.account("shop")


@pytest.fixture
def hold(db: Database, alice: Account, shop: Account) -> Callable[..., Hold]:
    def make(amount: int, expires_in: dt.timedelta = DAY, **kw: Any) -> Hold:
        return db.transact(
            lambda s: svc.create_hold(
                s,
                source_id=alice.id,
                destination_id=shop.id,
                amount=amount,
                expires_in=expires_in,
                **kw,
            )
        )

    return make


def money(factory: Factory, account: Account) -> tuple[int, int, int]:
    a = factory.reload(account)
    return a.balance, a.held_total, a.available


def assert_books_ok(db: Database) -> None:
    with db.session() as s:
        report = core.verify_integrity(s)
        assert report.ok, report
        assert all(line.balanced for line in core.trial_balance(s))


# --------------------------------------------------------------------------- lifecycle


def test_hold_reserves_without_posting(
    db: Database, factory: Factory, alice: Account, shop: Account, hold: Callable[..., Hold]
) -> None:
    before = factory.reload(alice).version
    h = hold(700)
    assert h.status is HoldStatus.PENDING
    assert money(factory, alice) == (1_000, 700, 300)
    assert money(factory, shop) == (0, 0, 0)
    assert factory.reload(alice).version == before + 1
    with db.session() as s:
        assert len(core.list_entries(s, limit=10)) == 1  # only the deposit
    assert_books_ok(db)


def test_reserved_money_cannot_be_spent_or_held_again(
    db: Database, factory: Factory, alice: Account, shop: Account, hold: Callable[..., Hold]
) -> None:
    hold(700)
    with pytest.raises(InsufficientFunds) as spend:
        db.transact(
            lambda s: core.transfer(s, source_id=alice.id, destination_id=shop.id, amount=301)
        )
    assert spend.value.extra["available"] == 300
    assert spend.value.extra["held"] == 700
    with pytest.raises(InsufficientFunds):
        hold(301)
    db.transact(lambda s: core.transfer(s, source_id=alice.id, destination_id=shop.id, amount=300))
    assert money(factory, alice) == (700, 700, 0)


def test_full_capture_moves_the_money(
    db: Database, factory: Factory, alice: Account, shop: Account, hold: Callable[..., Hold]
) -> None:
    h = hold(1_000, description="order 7", external_ref="ord_7")
    done = db.transact(lambda s: svc.capture_hold(s, h.id, effective_date=dt.date(2026, 12, 1)))
    assert (done.status, done.captured_amount) == (HoldStatus.CAPTURED, 1_000)
    assert money(factory, alice) == (0, 0, 0)
    assert money(factory, shop) == (1_000, 0, 1_000)
    with db.session() as s:
        assert done.entry_id is not None
        entry = core.get_entry(s, done.entry_id)
        assert (entry.description, entry.external_ref) == ("order 7", "ord_7")
        assert entry.effective_date == dt.date(2026, 12, 1)
    assert_books_ok(db)


def test_partial_capture_releases_the_rest(
    db: Database, factory: Factory, alice: Account, shop: Account, hold: Callable[..., Hold]
) -> None:
    h = hold(800)
    other = hold(100)
    db.transact(lambda s: svc.capture_hold(s, h.id, amount=250))
    assert money(factory, alice) == (750, 100, 650)  # the other hold is untouched
    assert money(factory, shop) == (250, 0, 250)
    db.transact(lambda s: svc.void_hold(s, other.id))
    assert_books_ok(db)


@pytest.mark.parametrize("amount", [0, -1, 501])
def test_capture_amount_must_be_within_the_hold(
    db: Database, factory: Factory, alice: Account, hold: Callable[..., Hold], amount: int
) -> None:
    h = hold(500)
    with pytest.raises(ValidationFailed):
        db.transact(lambda s: svc.capture_hold(s, h.id, amount=amount))
    assert money(factory, alice) == (1_000, 500, 500)


def test_void_releases_everything(
    db: Database, factory: Factory, alice: Account, hold: Callable[..., Hold]
) -> None:
    h = hold(600)
    done = db.transact(lambda s: svc.void_hold(s, h.id))
    assert done.status is HoldStatus.VOIDED
    assert done.resolved_at is not None
    assert money(factory, alice) == (1_000, 0, 1_000)


@pytest.mark.parametrize("first", ["capture", "void"])
@pytest.mark.parametrize("second", ["capture", "void"])
def test_a_hold_ends_only_once(
    db: Database,
    factory: Factory,
    alice: Account,
    hold: Callable[..., Hold],
    first: str,
    second: str,
) -> None:
    act = {"capture": svc.capture_hold, "void": svc.void_hold}
    h = hold(400)
    db.transact(lambda s: act[first](s, h.id))
    after = money(factory, alice)
    with pytest.raises(HoldNotPending) as exc:
        db.transact(lambda s: act[second](s, h.id))
    assert exc.value.extra["hold_status"] == {"capture": "captured", "void": "voided"}[first]
    assert money(factory, alice) == after


def test_captured_entry_can_be_reversed_as_a_refund(
    db: Database, factory: Factory, alice: Account, hold: Callable[..., Hold]
) -> None:
    h = hold(400)
    done = db.transact(lambda s: svc.capture_hold(s, h.id))
    db.transact(lambda s: core.reverse_entry(s, done.entry_id))
    assert money(factory, alice) == (1_000, 0, 1_000)
    assert_books_ok(db)


def test_reversing_a_deposit_cannot_take_reserved_money(
    db: Database, alice: Account, hold: Callable[..., Hold]
) -> None:
    hold(1)
    with db.session() as s:
        [deposit] = core.list_entries(s, limit=5)
    with pytest.raises(InsufficientFunds):
        db.transact(lambda s: core.reverse_entry(s, deposit.id))


def test_debit_normal_and_overdraft_accounts(db: Database, factory: Factory) -> None:
    """Asset accounts work the same way round, and allow_negative accounts may over-hold."""
    bank = factory.account("bank", type=AccountType.ASSET, allow_negative=True)
    float_ = factory.account("float", type=AccountType.ASSET)
    h = db.transact(
        lambda s: svc.create_hold(
            s, source_id=bank.id, destination_id=float_.id, amount=50, expires_in=DAY
        )
    )
    assert money(factory, bank) == (0, 50, -50)
    db.transact(lambda s: svc.capture_hold(s, h.id))
    assert money(factory, bank) == (-50, 0, -50)
    assert money(factory, float_) == (50, 0, 50)
    assert_books_ok(db)


def test_impossible_holds_are_refused_up_front(
    db: Database, factory: Factory, alice: Account, shop: Account
) -> None:
    def create(**kw: Any) -> None:
        args: dict[str, Any] = {
            "source_id": alice.id,
            "destination_id": shop.id,
            "amount": 1,
            "expires_in": DAY,
        }
        db.transact(lambda s: svc.create_hold(s, **(args | kw)))

    asset = factory.account(type=AccountType.ASSET)
    euro = factory.account(currency="EUR")
    cases: list[tuple[type[LedgerError], dict[str, Any]]] = [
        (ValidationFailed, {"destination_id": alice.id}),
        (ValidationFailed, {"destination_id": asset.id}),  # other normal side
        (CurrencyMismatch, {"destination_id": euro.id}),
        (NotFound, {"destination_id": uuid.uuid4()}),
        (ValidationFailed, {"amount": 0}),
        (ValidationFailed, {"amount": 2**63}),
        (ValidationFailed, {"expires_in": dt.timedelta(0)}),
    ]
    for error, kw in cases:
        with pytest.raises(error):
            create(**kw)
    assert money(factory, alice) == (1_000, 0, 1_000)


# --------------------------------------------------------------------------- expiry


def test_expired_hold_cannot_be_captured_before_the_sweeper_runs(
    db: Database, factory: Factory, alice: Account, hold: Callable[..., Hold]
) -> None:
    h = hold(400, INSTANT)
    with pytest.raises(HoldExpired):
        db.transact(lambda s: svc.capture_hold(s, h.id))
    assert money(factory, alice) == (1_000, 400, 600)  # still reserved until released
    assert db.transact(hold_release.expire_batch) == 1
    assert money(factory, alice) == (1_000, 0, 1_000)
    for act in (svc.capture_hold, svc.void_hold):
        with pytest.raises(HoldExpired):
            db.transact(lambda s, act=act: act(s, h.id))


def test_sweep_takes_only_overdue_holds_in_batches(
    db: Database, factory: Factory, alice: Account, hold: Callable[..., Hold]
) -> None:
    for _ in range(5):
        hold(10, INSTANT)
    live = hold(100)
    assert [db.transact(lambda s: hold_release.expire_batch(s, limit=2)) for _ in range(4)] == [
        2,
        2,
        1,
        0,
    ]
    assert money(factory, alice) == (1_000, 100, 900)
    with db.session() as s:
        assert svc.get_hold(s, live.id).status is HoldStatus.PENDING
    assert_books_ok(db)


def test_overdue_holds_do_not_block_spending_when_no_sweeper_runs(
    db: Database, factory: Factory, alice: Account, shop: Account, hold: Callable[..., Hold]
) -> None:
    stale = hold(900, INSTANT)
    live = hold(100)
    db.transact(lambda s: core.transfer(s, source_id=alice.id, destination_id=shop.id, amount=900))
    assert money(factory, alice) == (100, 100, 0)
    with db.session() as s:
        assert svc.get_hold(s, stale.id).status is HoldStatus.EXPIRED
        assert svc.get_hold(s, live.id).status is HoldStatus.PENDING
    db.transact(lambda s: svc.void_hold(s, live.id))

    hold(100, INSTANT)
    hold(100)  # a new hold reclaims expired reservations too
    assert money(factory, alice) == (100, 100, 0)
    assert_books_ok(db)


def test_failed_spend_does_not_expire_anything(
    db: Database, factory: Factory, alice: Account, shop: Account, hold: Callable[..., Hold]
) -> None:
    h = hold(500, INSTANT)
    with pytest.raises(InsufficientFunds):
        db.transact(
            lambda s: core.transfer(s, source_id=alice.id, destination_id=shop.id, amount=5_000)
        )
    with db.session() as s:
        assert svc.get_hold(s, h.id).status is HoldStatus.PENDING
        assert "hold.expired" not in s.scalars(select(WebhookEvent.type)).all()


# --------------------------------------------------------------------------- database guards


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM holds",
        "UPDATE holds SET amount = amount - 1",
        "UPDATE holds SET expires_at = expires_at + interval '1 day'",
        "UPDATE holds SET status = 'captured', resolved_at = now()",  # no entry
        "UPDATE holds SET status = 'voided'",  # no resolved_at
        "UPDATE accounts SET held_total = -1",
        "UPDATE accounts SET held_total = 1001 WHERE code = 'alice'",  # more than the balance
        "UPDATE accounts SET credit_total = 399 WHERE code = 'alice'",  # spends held money
    ],
)
def test_database_rejects_tampering(db: Database, hold: Callable[..., Hold], sql: str) -> None:
    hold(400)
    with pytest.raises(IntegrityError), db.engine.begin() as c:
        c.execute(text(sql))


def test_database_rejects_resolving_twice(db: Database, hold: Callable[..., Hold]) -> None:
    h = hold(400)
    db.transact(lambda s: svc.void_hold(s, h.id))
    with pytest.raises(DBAPIError, match="already voided"), db.engine.begin() as c:
        c.execute(text("UPDATE holds SET status = 'pending', resolved_at = NULL"))


def test_integrity_check_finds_a_drifted_hold_total(
    db: Database, alice: Account, hold: Callable[..., Hold]
) -> None:
    hold(400)
    with db.engine.begin() as c:
        c.execute(text("UPDATE accounts SET held_total = 399 WHERE code = 'alice'"))
    with db.session() as s:
        report = core.verify_integrity(s)
    assert not report.ok
    assert report.drifted_holds == [
        {"account_id": str(alice.id), "code": "alice", "cached": 399, "computed": 400}
    ]


# --------------------------------------------------------------------------- concurrency


@pytest.mark.slow
def test_racing_holds_never_reserve_more_than_the_balance(
    db: Database, factory: Factory, alice: Account, hold: Callable[..., Hold]
) -> None:
    barrier = threading.Barrier(20)

    def attempt(_: int) -> bool:
        barrier.wait()
        try:
            hold(300)
        except InsufficientFunds:
            return False
        return True

    with ThreadPoolExecutor(20) as pool:
        assert sum(pool.map(attempt, range(20))) == 3
    assert money(factory, alice) == (1_000, 900, 100)


@pytest.mark.slow
def test_racing_captures_and_voids_have_one_winner(
    db: Database, factory: Factory, alice: Account, shop: Account, hold: Callable[..., Hold]
) -> None:
    for _ in range(5):
        h = hold(100)
        barrier = threading.Barrier(12)

        def attempt(i: int, h: Hold = h, barrier: threading.Barrier = barrier) -> bool:
            act = svc.capture_hold if i % 2 else svc.void_hold
            barrier.wait()
            try:
                db.transact(lambda s: act(s, h.id))
            except HoldNotPending:
                return False
            return True

        with ThreadPoolExecutor(12) as pool:
            assert sum(pool.map(attempt, range(12))) == 1
    with db.session() as s:
        captured = len(svc.list_holds(s, limit=10, status=HoldStatus.CAPTURED))
    assert money(factory, alice) == (1_000 - 100 * captured, 0, 1_000 - 100 * captured)
    assert money(factory, shop)[0] == 100 * captured


@pytest.mark.slow
def test_mixed_load_with_two_sweepers_keeps_the_books_right(db: Database, factory: Factory) -> None:
    """Transfers, holds, captures, voids and expiry at once over a few hot accounts. No
    retries allowed: a deadlock between the hold and account lock orders fails the test."""
    wallets = [factory.account(f"w{i}") for i in range(4)]
    for w in wallets:
        fund(db, factory, w, 500)
    stop = threading.Event()

    def sweeper() -> int:
        n = 0
        while not stop.is_set():
            n += db.transact(lambda s: hold_release.expire_batch(s, limit=5), retries=0)
            time.sleep(0.002)
        return n

    def worker(seed: int) -> None:
        rng = random.Random(seed)
        mine: list[uuid.UUID] = []
        for _ in range(50):
            a, b = rng.sample(wallets, 2)
            amount = rng.randint(1, 250)
            roll = rng.random()
            try:
                if roll < 0.45:
                    ttl = dt.timedelta(milliseconds=rng.choice([1, 20, 60_000]))
                    h = db.transact(
                        lambda s, a=a, b=b, n=amount, ttl=ttl: svc.create_hold(
                            s, source_id=a.id, destination_id=b.id, amount=n, expires_in=ttl
                        ),
                        retries=0,
                    )
                    mine.append(h.id)
                elif roll < 0.8 and mine:
                    act = rng.choice([svc.capture_hold, svc.void_hold])
                    h_id = mine.pop(rng.randrange(len(mine)))
                    db.transact(lambda s, act=act, h_id=h_id: act(s, h_id), retries=0)
                else:
                    db.transact(
                        lambda s, a=a, b=b, n=amount: core.transfer(
                            s, source_id=a.id, destination_id=b.id, amount=n
                        ),
                        retries=0,
                    )
            except (InsufficientFunds, HoldExpired):
                pass

    with ThreadPoolExecutor(12) as pool:
        sweepers = [pool.submit(sweeper) for _ in range(2)]
        try:
            list(pool.map(worker, range(10)))
        finally:
            stop.set()
        assert sum(f.result() for f in sweepers) > 0
    with db.session() as s:
        accounts = [core.get_account(s, w.id) for w in wallets]
        assert sum(a.balance for a in accounts) == 2_000
        assert all(a.available >= 0 for a in accounts)
    assert_books_ok(db)


# --------------------------------------------------------------------------- model

op = st.one_of(
    st.tuples(st.just("hold"), st.integers(0, 1), st.integers(1, 400), st.booleans()),
    st.tuples(st.just("capture"), st.integers(0, 20), st.integers(1, 400), st.booleans()),
    st.tuples(st.just("void"), st.integers(0, 20), st.just(0), st.just(False)),
    st.tuples(st.just("transfer"), st.integers(0, 1), st.integers(1, 400), st.just(False)),
    st.tuples(st.just("sweep"), st.just(0), st.just(0), st.just(False)),
)


@pytest.mark.slow
@hsettings(
    max_examples=50,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
@given(st.lists(op, min_size=1, max_size=20))
def test_holds_match_a_simple_model(
    db: Database, factory: Factory, operations: list[tuple[str, int, int, bool]]
) -> None:
    """Two wallets, a dict of open holds as the model; checked after every step."""
    truncate(db)
    wallets = [factory.account("a"), factory.account("b")]
    for w in wallets:
        fund(db, factory, w, 500)
    balance = [500, 500]
    holds: list[dict[str, Any]] = []  # {id, src, amount, open, overdue}

    def open_holds(src: int) -> list[dict[str, Any]]:
        return [h for h in holds if h["open"] and h["src"] == src]

    def can_spend(src: int, amount: int) -> bool:
        """Expected outcome; overdue holds are released when they are in the way."""
        if balance[src] - sum(h["amount"] for h in open_holds(src)) >= amount:
            return True
        if balance[src] - sum(h["amount"] for h in open_holds(src) if not h["overdue"]) < amount:
            return False
        for h in open_holds(src):
            h["open"] = not h["overdue"]
        return True

    for kind, n, amount, flag in operations:
        if kind in ("hold", "transfer"):
            src, dst = wallets[n], wallets[1 - n]
            expected = can_spend(n, amount)
            try:
                if kind == "hold":
                    h = db.transact(
                        lambda s, src=src, dst=dst, amount=amount, flag=flag: svc.create_hold(
                            s,
                            source_id=src.id,
                            destination_id=dst.id,
                            amount=amount,
                            expires_in=INSTANT if flag else DAY,
                        )
                    )
                    holds.append(
                        {"id": h.id, "src": n, "amount": amount, "open": True, "overdue": flag}
                    )
                else:
                    db.transact(
                        lambda s, src=src, dst=dst, amount=amount: core.transfer(
                            s, source_id=src.id, destination_id=dst.id, amount=amount
                        )
                    )
                    balance[n] -= amount
                    balance[1 - n] += amount
                assert expected
            except InsufficientFunds:
                assert not expected
        elif kind == "sweep":
            overdue = [h for h in holds if h["open"] and h["overdue"]]
            assert db.transact(hold_release.expire_batch) == len(overdue)
            for h in overdue:
                h["open"] = False
        elif holds:
            m = holds[n % len(holds)]
            part = min(amount, m["amount"]) if flag else None
            try:
                if kind == "capture":
                    db.transact(lambda s, m=m, part=part: svc.capture_hold(s, m["id"], amount=part))
                    moved = part or m["amount"]
                    balance[m["src"]] -= moved
                    balance[1 - m["src"]] += moved
                    assert not m["overdue"]
                else:
                    db.transact(lambda s, m=m: svc.void_hold(s, m["id"]))
                assert m["open"]
                m["open"] = False
            except HoldNotPending:
                assert not m["open"]
            except HoldExpired:
                assert m["overdue"]

        for i, w in enumerate(wallets):
            held = sum(h["amount"] for h in open_holds(i))
            assert money(factory, w) == (balance[i], held, balance[i] - held)
    assert_books_ok(db)


# --------------------------------------------------------------------------- API


def test_api_lifecycle(client: TestClient, factory: Factory, alice: Account, shop: Account) -> None:
    body = {
        "source_account_id": str(alice.id),
        "destination_account_id": str(shop.id),
        "amount": 600,
        "external_ref": "ord_9",
        "metadata": {"order": 9},
    }
    assert client.post("/v1/holds", json=body).status_code == 400  # Idempotency-Key required
    first = client.post("/v1/holds", json=body, headers={"Idempotency-Key": "h1"})
    again = client.post("/v1/holds", json=body, headers={"Idempotency-Key": "h1"})
    assert first.status_code == 201, first.text
    assert again.json() == first.json()
    assert again.headers["Idempotent-Replayed"] == "true"
    h = first.json()
    created = dt.datetime.fromisoformat(h["created_at"])
    ttl = dt.datetime.fromisoformat(h["expires_at"]) - created
    assert abs(ttl - dt.timedelta(days=7)) < dt.timedelta(minutes=1)

    account = client.get(f"/v1/accounts/{alice.id}").json()
    assert (account["balance"], account["held"], account["available"]) == (1_000, 600, 400)
    current = client.get(f"/v1/accounts/{alice.id}/balance").json()
    assert (current["balance"], current["held"], current["available"]) == (1_000, 600, 400)
    past = client.get(f"/v1/accounts/{alice.id}/balance?as_of=2026-01-01").json()
    assert (past["held"], past["available"]) == (None, None)

    done = client.post(
        f"/v1/holds/{h['id']}/capture", json={"amount": 450}, headers={"Idempotency-Key": "c1"}
    )
    assert done.status_code == 200, done.text
    assert (done.json()["status"], done.json()["captured_amount"]) == ("captured", 450)
    replay = client.post(
        f"/v1/holds/{h['id']}/capture", json={"amount": 450}, headers={"Idempotency-Key": "c1"}
    )
    assert replay.json() == done.json()
    entry = client.get(f"/v1/entries/{done.json()['entry_id']}").json()
    assert {p["amount"] for p in entry["postings"]} == {450}
    assert client.get(f"/v1/holds/{h['id']}").json() == done.json()
    late = client.post(f"/v1/holds/{h['id']}/void", headers={"Idempotency-Key": "v1"})
    assert late.status_code == 409
    assert late.json()["type"].endswith("/hold_not_pending")
    assert late.json()["extra"]["entry_id"] == entry["id"]
    assert client.get("/v1/reports/integrity").json()["drifted_holds"] == []


def test_api_void_without_body_and_expired_problem(
    client: TestClient, alice: Account, hold: Callable[..., Hold]
) -> None:
    h = hold(10)
    voided = client.post(f"/v1/holds/{h.id}/void", headers={"Idempotency-Key": "v"})
    assert (voided.status_code, voided.json()["status"]) == (200, "voided")
    late = client.post(
        f"/v1/holds/{hold(10, INSTANT).id}/capture", headers={"Idempotency-Key": "c"}
    )
    assert late.status_code == 409
    assert late.json()["type"].endswith("/hold_expired")
    missing = client.post(f"/v1/holds/{uuid.uuid4()}/void", headers={"Idempotency-Key": "m"})
    assert missing.status_code == 404


def test_api_list_filters_and_pages(
    client: TestClient, alice: Account, shop: Account, hold: Callable[..., Hold], db: Database
) -> None:
    ids = [str(hold(10, external_ref=f"r{i}").id) for i in range(3)]
    db.transact(lambda s: svc.void_hold(s, uuid.UUID(ids[1])))

    def listed(query: str) -> list[str]:
        out: list[str] = []
        cursor = ""
        while True:
            page = client.get(f"/v1/holds?limit=1{query}{cursor}").json()
            out += [h["id"] for h in page["data"]]
            if page["next_cursor"] is None:
                return out
            cursor = f"&cursor={page['next_cursor']}"

    assert listed("") == ids
    assert listed("&status=pending") == [ids[0], ids[2]]
    assert listed("&external_ref=r1") == [ids[1]]
    assert listed(f"&account_id={alice.id}") == ids
    assert listed(f"&account_id={shop.id}") == []


def test_api_limits_the_lifetime(settings: Settings, db: Database, alice: Account, shop: Account):
    capped = settings.model_copy(update={"hold_max_ttl_seconds": 60})
    body = {
        "source_account_id": str(alice.id),
        "destination_account_id": str(shop.id),
        "amount": 1,
    }
    with TestClient(create_app(capped, db), headers=bearer(make_key(db))) as c:
        for ttl, status in ((60, 201), (61, 422), (0, 422)):
            r = c.post(
                "/v1/holds",
                json=body | {"expires_in_seconds": ttl},
                headers={"Idempotency-Key": f"ttl{ttl}"},
            )
            assert r.status_code == status, r.text
        # The default lifetime (7 days here) never exceeds the maximum.
        r = c.post("/v1/holds", json=body, headers={"Idempotency-Key": "default"})
        assert r.status_code == 201


# --------------------------------------------------------------------------- events, metrics, CLI


def test_each_transition_emits_an_event_equal_to_the_api_body(
    db: Database, hold: Callable[..., Hold]
) -> None:
    captured, voided, _ = hold(10), hold(20), hold(30, INSTANT)
    db.transact(lambda s: svc.capture_hold(s, captured.id, amount=5))
    db.transact(lambda s: svc.void_hold(s, voided.id))
    db.transact(hold_release.expire_batch)
    with db.session() as s:
        events = [
            (e.type, e.payload)
            for e in s.scalars(select(WebhookEvent).order_by(WebhookEvent.seq))
            if e.type.startswith("hold.")
        ]
        final = {
            str(h.id): HoldOut.of(h).model_dump(mode="json") for h in svc.list_holds(s, limit=10)
        }
    assert [t for t, _ in events] == [
        "hold.created",
        "hold.created",
        "hold.created",
        "hold.captured",
        "hold.voided",
        "hold.expired",
    ]
    for _, payload in events[3:]:
        assert payload == final[payload["id"]]


def gauges(db: Database) -> dict[str, float]:
    return {
        f.name: f.samples[0].value
        for f in metrics.LedgerStateCollector(db).collect()
        if f.name.startswith("ledger_hold")
    }


def test_metrics(db: Database, hold: Callable[..., Hold]) -> None:
    created = metrics.HOLDS.labels("created")
    before = created._value.get()
    hold(10)
    with pytest.raises(InsufficientFunds):
        hold(5_000)
    assert created._value.get() == before + 1
    assert gauges(db) == {"ledger_holds_pending": 1, "ledger_hold_expiry_lag_seconds": 0}
    hold(10, INSTANT)
    time.sleep(0.01)
    state = gauges(db)
    assert state["ledger_holds_pending"] == 2
    assert 0 < state["ledger_hold_expiry_lag_seconds"] < 60


def test_cli_expire_holds(
    db: Database,
    database_url: str,
    hold: Callable[..., Hold],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("LEDGER_DATABASE_URL", database_url)
    get_settings.cache_clear()
    try:
        for _ in range(3):
            hold(10, INSTANT)
        assert cli.main(["expire-holds", "--batch-size", "2"]) == 0
        assert "expired 3 hold(s)" in capsys.readouterr().out
        assert cli.main(["verify"]) == 0
        assert '"drifted_holds": []' in capsys.readouterr().out
    finally:
        get_settings.cache_clear()
