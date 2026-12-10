"""Webhook worker throughput: queue N events, then drain them with K worker processes'
worth of threads against the reference receiver on localhost.

LEDGER_DATABASE_URL=... uv run python scripts/bench_webhooks.py --events 5000 --workers 1 2 4
"""

from __future__ import annotations

import argparse
import threading
import time
import uuid

from sqlalchemy import text

from ledger.config import Settings
from ledger.db import Database
from ledger.webhooks import service as wh
from ledger.webhooks.receiver import Server, State, make_handler
from ledger.webhooks.worker import Worker, make_client


def queue(db: Database, url: str, n: int) -> str:
    def tx(s: object) -> str:
        e = wh.create_endpoint(s, url=url, allow_http=True)  # type: ignore[arg-type]
        for i in range(n):
            wh.emit(s, "entry.posted", {"id": str(uuid.uuid4()), "n": i})  # type: ignore[arg-type]
        return e.secret

    return db.transact(tx)  # type: ignore[arg-type]


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--events", type=int, default=5000)
    p.add_argument("--workers", type=int, nargs="+", default=[1, 2, 4])
    p.add_argument("--batch", type=int, default=50)
    a = p.parse_args()

    settings = Settings(webhook_batch_size=a.batch, db_pool_size=20, webhook_allow_http=True)
    db = Database(settings)
    state = State()
    server = Server(("127.0.0.1", 0), make_handler(state))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/hook"

    print("| workers | batch | deliveries/s | seconds |")
    print("|---:|---:|---:|---:|")
    for k in a.workers:
        with db.engine.begin() as c:
            c.execute(text("UPDATE webhook_endpoints SET enabled = false"))
            c.execute(
                text("UPDATE webhook_deliveries SET status = 'dead' WHERE status = 'pending'")
            )
        state.secret = queue(db, url, a.events)
        workers = [Worker(db, settings, make_client(settings)) for _ in range(k)]

        def run(w: Worker) -> None:
            while w.run_once():
                pass

        start = time.perf_counter()
        threads = [threading.Thread(target=run, args=(w,)) for w in workers]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        took = time.perf_counter() - start
        for w in workers:
            w.close()
        assert state.rejected == 0, "signature rejected"
        print(f"| {k} | {a.batch} | {a.events / took:.0f} | {took:.1f} |")
    server.shutdown()
    db.dispose()


if __name__ == "__main__":
    main()
