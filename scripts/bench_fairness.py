"""Worker fairness under a broken receiver: how long a healthy endpoint's events wait
while another endpoint has a backlog of overdue retries, with and without the
per-endpoint share and circuit breaker.

A producer emits one event every ``--interval`` seconds for the healthy endpoint while
the broken endpoint starts with ``--backlog`` deliveries that are 10 minutes overdue.
"refused" points the broken endpoint at a closed port (fast failures); "slow" at a
receiver that answers after the attempt timeout (every attempt takes the full timeout).

LEDGER_DATABASE_URL=... uv run python scripts/bench_fairness.py
"""

from __future__ import annotations

import argparse
import json
import socket
import statistics
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from sqlalchemy import text
from sqlalchemy.orm import Session

from ledger.config import Settings
from ledger.db import Database
from ledger.webhooks import service as wh
from ledger.webhooks.worker import Worker, make_client


class Handler(BaseHTTPRequestHandler):
    received: dict[str, float]
    slow_seconds: float

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path == "/slow":
            time.sleep(self.slow_seconds)
            self.send_response(503)
        else:
            data = json.loads(body)["data"]
            self.received.setdefault(data["id"], time.time() - data["t"])
            self.send_response(204)
        self.end_headers()

    def log_message(self, *args: object) -> None:
        pass


class Server(ThreadingHTTPServer):
    request_queue_size = 128  # the stdlib default of 5 drops connections under load
    daemon_threads = True


def closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def reset(db: Database) -> None:
    with db.engine.begin() as c:
        c.execute(
            text("TRUNCATE webhook_attempts, webhook_deliveries, webhook_events, webhook_endpoints")
        )


def run(
    db: Database, settings: Settings, base: str, mode: str, a: argparse.Namespace
) -> tuple[list[float], int, int]:
    reset(db)
    received: dict[str, float] = {}
    Handler.received = received
    healthy_url = f"{base}/ok"
    broken_url = f"http://127.0.0.1:{closed_port()}/hook" if mode == "refused" else f"{base}/slow"

    def setup(s: Session) -> tuple[uuid.UUID, uuid.UUID]:
        healthy = wh.create_endpoint(s, url=healthy_url, allow_http=True)
        broken = wh.create_endpoint(s, url=broken_url, allow_http=True)
        for i in range(a.backlog):
            wh.emit(s, "ping", {"id": f"b{i}", "t": 0}, only_endpoint=broken.id)
        return healthy.id, broken.id

    healthy, broken = db.transact(setup)
    with db.engine.begin() as c:
        c.execute(text("UPDATE webhook_deliveries SET next_attempt_at = now() - interval '10 min'"))

    stop = threading.Event()
    worker = Worker(db, settings, make_client(settings))
    t = threading.Thread(target=worker.run_forever, args=(stop,))
    t.start()
    ids = []
    for i in range(a.events):
        eid = f"h{i}"
        ids.append(eid)
        db.transact(
            lambda s, eid=eid: wh.emit(
                s, "ping", {"id": eid, "t": time.time()}, only_endpoint=healthy
            )
        )
        time.sleep(a.interval)
    deadline = time.time() + a.wait
    while time.time() < deadline and len(received) < len(ids):
        time.sleep(0.05)
    stop.set()
    t.join()
    worker.close()
    with db.engine.connect() as c:
        spent = c.execute(
            text(
                "SELECT coalesce(sum(attempts), 0) FROM webhook_deliveries WHERE endpoint_id = :e"
            ),
            {"e": broken},
        ).scalar_one()
    latencies = [received[i] for i in ids if i in received]
    return latencies, len(ids) - len(latencies), int(spent)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--backlog", type=int, default=2000)
    p.add_argument("--events", type=int, default=200)
    p.add_argument("--interval", type=float, default=0.05)
    p.add_argument("--wait", type=float, default=60.0, help="seconds to wait after the last emit")
    p.add_argument("--modes", nargs="+", default=["refused", "slow"])
    a = p.parse_args()

    common = {
        "webhook_allow_http": True,
        "webhook_batch_size": 50,
        "webhook_timeout_seconds": 1.0,
        "webhook_poll_interval_seconds": 0.05,
        "db_pool_size": 20,
    }
    configs = {
        "no share, no breaker": {
            "webhook_max_per_endpoint": 50,
            "webhook_circuit_failure_threshold": 0,
        },
        "share 10 + breaker 5": {
            "webhook_max_per_endpoint": 10,
            "webhook_circuit_failure_threshold": 5,
        },
    }
    Handler.slow_seconds = 1.5
    server = Server(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    print(f"backlog {a.backlog} overdue deliveries on the broken endpoint, {a.events} events")
    print(
        "| broken endpoint | worker | healthy p50 | healthy p99 | not delivered "
        "| attempts on broken |"
    )
    print("|---|---|---:|---:|---:|---:|")
    for mode in a.modes:
        for name, cfg in configs.items():
            settings = Settings(**{**common, **cfg})
            db = Database(settings)
            lat, missing, spent = run(db, settings, base, mode, a)
            if lat:
                q = statistics.quantiles(lat, n=100) if len(lat) > 1 else [lat[0]] * 99
                p50, p99 = f"{statistics.median(lat) * 1000:.0f} ms", f"{q[98] * 1000:.0f} ms"
            else:
                p50 = p99 = "n/a"
            print(f"| {mode} | {name} | {p50} | {p99} | {missing} | {spent} |")
            db.dispose()
    server.shutdown()


if __name__ == "__main__":
    main()
