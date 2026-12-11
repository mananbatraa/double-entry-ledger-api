"""Reconciliation benchmark: book N bank movements, print a realistic statement for them
(dates drift up to the window, 60% keep their reference, 2% never reach the bank, 1% are
bank-only fees), upload it through the API and time it. Also times the pure matcher.

uv run python scripts/bench_reconcile.py --api http://localhost:8000 --entries 10000
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import os
import random
import time
import uuid

import httpx

from ledger.domain import ReconciliationItemKind as K
from ledger.reconciliation.matching import LedgerLine, match
from ledger.reconciliation.statement import StatementLine

START = dt.date(2026, 11, 1)


def book(c: httpx.Client, n: int, run: str, days: int) -> tuple[str, list[tuple]]:
    def acct(code: str, type_: str) -> str:
        r = c.post(
            "/v1/accounts",
            json={
                "code": f"bench:{run}:{code}",
                "name": code,
                "type": type_,
                "currency": "USD",
                "allow_negative": True,
            },
        )
        r.raise_for_status()
        return str(r.json()["id"])

    bank, other = acct("bank", "asset"), acct("other", "equity")
    booked = []
    for i in range(n):
        amount = random.choice([1, -1]) * random.randint(100, 50_000)
        on = START + dt.timedelta(days=random.randint(0, days - 1))
        ref = f"pay-{run}-{i}"
        d = "debit" if amount > 0 else "credit"
        o = "credit" if amount > 0 else "debit"
        c.post(
            "/v1/entries",
            headers={"Idempotency-Key": ref},
            json={
                "effective_date": on.isoformat(),
                "external_ref": ref,
                "postings": [
                    {"account_id": bank, "direction": d, "amount": abs(amount), "currency": "USD"},
                    {"account_id": other, "direction": o, "amount": abs(amount), "currency": "USD"},
                ],
            },
        ).raise_for_status()
        booked.append((on, amount, ref))
    return bank, booked


def statement(booked: list[tuple], window: int) -> tuple[str, int]:
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["date", "amount", "reference", "description"])
    missing = 0
    for on, amount, ref in booked:
        if random.random() < 0.02:
            missing += 1
            continue
        shift = dt.timedelta(days=random.randint(0, window))  # banks clear later, not earlier
        w.writerow(
            [(on + shift).isoformat(), f"{amount / 100:.2f}", ref if random.random() < 0.6 else ""]
        )
    for _ in range(len(booked) // 100):
        on = START + dt.timedelta(days=random.randint(0, 27))
        w.writerow([on.isoformat(), f"-{random.randint(1, 900) / 100:.2f}", "", "bank fee"])
    return out.getvalue(), missing


def bench_pure(n: int, window: int) -> float:
    ledger = [
        LedgerLine(
            uuid.uuid4(),
            i,
            START + dt.timedelta(days=random.randint(0, 29)),
            random.randint(-500, 500) or 1,
        )
        for i in range(n)
    ]
    stmt = [
        StatementLine(i + 2, x.date + dt.timedelta(days=random.randint(0, window)), x.amount)
        for i, x in enumerate(ledger)
    ]
    t = time.perf_counter()
    items = match(stmt, ledger, period=(START, START + dt.timedelta(days=40)), window_days=window)
    took = time.perf_counter() - t
    assert sum(i.kind is K.MATCHED for i in items) == n
    return took


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--api", default="http://localhost:8000")
    p.add_argument("--entries", type=int, default=5000)
    p.add_argument("--window", type=int, default=3)
    p.add_argument("--pure", type=int, default=50_000, help="lines for the pure matcher run")
    p.add_argument("--api-key", default=os.environ.get("LEDGER_API_KEY", ""))
    args = p.parse_args()
    random.seed(7)

    took = bench_pure(args.pure, args.window)
    print(f"pure matcher: {args.pure} lines in {took * 1000:.0f} ms ({args.pure / took:,.0f}/s)")

    run = uuid.uuid4().hex[:6]
    with httpx.Client(
        base_url=args.api, timeout=300, headers={"Authorization": f"Bearer {args.api_key}"}
    ) as c:
        t = time.perf_counter()
        bank, booked = book(c, args.entries, run, days=28)
        print(f"booked {len(booked)} entries in {time.perf_counter() - t:.1f} s")
        body, missing = statement(booked, args.window)
        t = time.perf_counter()
        r = c.post(
            f"/v1/accounts/{bank}/reconciliations",
            files={"statement": ("bench.csv", body.encode(), "text/csv")},
            data={"date_window_days": str(args.window)},
        )
        took = time.perf_counter() - t
        r.raise_for_status()
        res = r.json()
    lines = res["statement_lines"]
    print(
        f"API reconcile: {lines} statement lines vs {len(booked)} entries in {took:.2f} s "
        f"({lines / took:,.0f} lines/s)"
    )
    print(
        f"  matched={res['matched']} mismatches={res['amount_mismatches']} "
        f"statement_only={res['statement_only']} ledger_only={res['ledger_only']} "
        f"(expected ledger_only <= {missing} + boundary drift, statement_only ~ fees)"
    )


if __name__ == "__main__":
    main()
