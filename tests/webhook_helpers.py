"""A fake webhook receiver (httpx MockTransport) and queue helpers for tests."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
from sqlalchemy import text

from ledger.config import Settings
from ledger.db import Database
from ledger.webhooks.worker import Worker, make_client

Responder = Callable[[httpx.Request], httpx.Response]


@dataclass
class Receiver:
    """Records every request; answers with ``responder`` (default 200)."""

    responder: Responder = field(default=lambda _: httpx.Response(200, text="ok"))
    requests: list[httpx.Request] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        with self.lock:
            self.requests.append(request)
        return self.responder(request)

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests]

    def types(self) -> list[str]:
        return [b["type"] for b in self.bodies()]


def make_worker(db: Database, settings: Settings, receiver: Receiver) -> Worker:
    return Worker(db, settings, make_client(settings, httpx.MockTransport(receiver)))


def make_all_due(db: Database) -> None:
    """Skip backoff waits, leases and circuit cooldowns: every pending delivery becomes
    due now, and every open circuit becomes half-open (one probe per batch)."""
    with db.engine.begin() as c:
        c.execute(
            text(
                "UPDATE webhook_endpoints SET circuit_open_until = now() - interval '1 second' "
                "WHERE circuit_open_until IS NOT NULL"
            )
        )
        c.execute(
            text(
                "UPDATE webhook_deliveries SET next_attempt_at = now() - interval '1 second' "
                "WHERE status = 'pending'"
            )
        )


def drain(worker: Worker, db: Database, *, rounds: int = 50) -> int:
    """Run the worker, fast-forwarding backoff, until nothing is pending."""
    sent = 0
    for _ in range(rounds):
        make_all_due(db)
        done = worker.run_once()
        if not done:
            return sent
        sent += len(done)
    raise AssertionError("queue did not drain")
