"""HTTP load benchmark: keyed transfers between wallets, low vs high contention.

LEDGER_API_KEY=ldgr_... uv run python scripts/bench.py --api http://localhost:8000 \
    --requests 2000 --concurrency 16
(create a key with `ledger api-keys create --name bench --scope all -q`)
"""

from __future__ import annotations

import argparse
import os
import random
import statistics
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import httpx

AUTH: dict[str, str] = {}


def setup(c: httpx.Client, wallets: int, run: str) -> list[str]:
    def acct(code: str, type_: str) -> str:
        r = c.post(
            "/v1/accounts",
            json={"code": f"bench:{run}:{code}", "name": code, "type": type_, "currency": "USD"},
        )
        r.raise_for_status()
        return str(r.json()["id"])

    cash = acct("cash", "asset")
    ids = [acct(f"w{i}", "liability") for i in range(wallets)]
    for w in ids:
        c.post(
            "/v1/entries",
            headers={"Idempotency-Key": uuid.uuid4().hex},
            json={
                "postings": [
                    {"account_id": cash, "direction": "debit", "amount": 10**9, "currency": "USD"},
                    {"account_id": w, "direction": "credit", "amount": 10**9, "currency": "USD"},
                ]
            },
        ).raise_for_status()
    return ids


def run(api: str, wallets: int, requests: int, concurrency: int) -> dict[str, float]:
    label = uuid.uuid4().hex[:6]
    with httpx.Client(base_url=api, timeout=30, headers=AUTH) as c:
        ids = setup(c, wallets, label)
    latencies: list[float] = []
    errors = 0

    def one(i: int) -> None:
        nonlocal errors
        rng = random.Random(i)
        src, dst = rng.sample(ids, 2)
        t0 = time.perf_counter()
        r = client.post(
            "/v1/transfers",
            headers={"Idempotency-Key": f"{label}-{i}"},
            json={"source_account_id": src, "destination_account_id": dst, "amount": 1},
        )
        latencies.append(time.perf_counter() - t0)
        if r.status_code != 201:
            errors += 1

    limits = httpx.Limits(max_connections=concurrency)
    with httpx.Client(base_url=api, timeout=30, limits=limits, headers=AUTH) as client:
        start = time.perf_counter()
        with ThreadPoolExecutor(concurrency) as pool:
            list(pool.map(one, range(requests)))
        elapsed = time.perf_counter() - start
    q = statistics.quantiles(latencies, n=100)
    return {
        "wallets": wallets,
        "rps": requests / elapsed,
        "p50_ms": q[49] * 1000,
        "p99_ms": q[98] * 1000,
        "errors": errors,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", default="http://localhost:8000")
    ap.add_argument("--requests", type=int, default=2000)
    ap.add_argument("--concurrency", type=int, default=16)
    ap.add_argument("--api-key", default=os.environ.get("LEDGER_API_KEY", ""))
    args = ap.parse_args()
    AUTH["Authorization"] = f"Bearer {args.api_key}"
    print("| wallets | transfers/s | p50 ms | p99 ms | errors |")
    print("|---:|---:|---:|---:|---:|")
    for wallets in (1000, 10, 2):
        r = run(args.api, wallets, args.requests, args.concurrency)
        print(
            f"| {r['wallets']:.0f} | {r['rps']:.0f} | {r['p50_ms']:.1f} | "
            f"{r['p99_ms']:.1f} | {r['errors']:.0f} |"
        )


if __name__ == "__main__":
    main()
