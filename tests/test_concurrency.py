"""Concurrent writers: balances never overdraw, money is conserved, no deadlocks leak out."""

from __future__ import annotations

import random
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from ledger.db import Database
from ledger.domain import AccountType, Direction, PostingSpec
from ledger.errors import InsufficientFunds
from ledger.services import ledger as svc
from tests.conftest import Factory

WALLETS = 6
START = 1_000
THREADS = 16
OPS_PER_THREAD = 40


@pytest.mark.slow
def test_random_concurrent_transfers_preserve_invariants(db: Database, factory: Factory) -> None:
    cash = factory.account("cash", type=AccountType.ASSET)
    wallets = [factory.account(f"w{i}") for i in range(WALLETS)]
    for w in wallets:
        db.transact(
            lambda s, w=w: svc.post_entry(
                s,
                postings=[
                    PostingSpec(cash.id, Direction.DEBIT, START, "USD"),
                    PostingSpec(w.id, Direction.CREDIT, START, "USD"),
                ],
            )
        )

    ok = 0
    rejected = 0
    lock = threading.Lock()
    barrier = threading.Barrier(THREADS)

    def worker(seed: int) -> None:
        nonlocal ok, rejected
        rng = random.Random(seed)
        barrier.wait()
        for _ in range(OPS_PER_THREAD):
            # Multi-leg entries touch several wallets in random order to provoke lock cycles.
            src, *dsts = rng.sample(wallets, rng.randint(2, 4))
            amounts = [rng.randint(1, 300) for _ in dsts]
            postings = [PostingSpec(src.id, Direction.DEBIT, sum(amounts), "USD")] + [
                PostingSpec(d.id, Direction.CREDIT, a, "USD")
                for d, a in zip(dsts, amounts, strict=True)
            ]
            rng.shuffle(postings)
            try:
                db.transact(lambda s, p=postings: svc.post_entry(s, postings=p))
                with lock:
                    ok += 1
            except InsufficientFunds:
                with lock:
                    rejected += 1

    with ThreadPoolExecutor(THREADS) as pool:
        list(pool.map(worker, range(THREADS)))

    assert ok + rejected == THREADS * OPS_PER_THREAD
    assert ok > 0
    with db.session() as s:
        balances = [svc.get_account(s, w.id).balance for w in wallets]
        assert all(b >= 0 for b in balances), balances
        assert sum(balances) == WALLETS * START
        assert svc.verify_integrity(s).ok
        assert all(line.balanced for line in svc.trial_balance(s))
        assert len(svc.list_entries(s, limit=10_000)) == WALLETS + ok


@pytest.mark.slow
def test_concurrent_spend_of_one_balance_never_overdraws(db: Database, factory: Factory) -> None:
    """Classic double-spend: 30 threads each try to move the full balance out."""
    cash = factory.account("cash", type=AccountType.ASSET)
    alice = factory.account("alice")
    sinks = [factory.account(f"sink{i}") for i in range(30)]
    db.transact(
        lambda s: svc.post_entry(
            s,
            postings=[
                PostingSpec(cash.id, Direction.DEBIT, 100, "USD"),
                PostingSpec(alice.id, Direction.CREDIT, 100, "USD"),
            ],
        )
    )
    barrier = threading.Barrier(len(sinks))

    def spend(i: int) -> bool:
        barrier.wait()
        try:
            db.transact(
                lambda s: svc.transfer(
                    s, source_id=alice.id, destination_id=sinks[i].id, amount=100
                )
            )
        except InsufficientFunds:
            return False
        return True

    with ThreadPoolExecutor(len(sinks)) as pool:
        wins = sum(pool.map(spend, range(len(sinks))))
    assert wins == 1
    assert factory.reload(alice).balance == 0
