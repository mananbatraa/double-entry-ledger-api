"""Idempotency keys with exactly-once semantics.

A client sends ``Idempotency-Key: <opaque string>`` on a mutating request. The first
request with a key runs; every later request with the same key and the same body gets the
stored response back without running again; the same key with a *different* body is
rejected.

How exactly-once holds under concurrency: the key row is inserted at the *start* of the
same transaction that performs the operation. A concurrent request with the same key
blocks on the primary-key index until the first transaction finishes. If the first one
committed, the second gets a unique violation, rolls back everything it did, and replays
the stored response. If the first one rolled back (for example a validation error), the
key was never stored and the second runs normally. Failed requests are therefore not
cached, so a client may retry after fixing the cause.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import delete, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ledger import metrics
from ledger.db import Database, sqlstate
from ledger.errors import IdempotencyKeyReused, ValidationFailed
from ledger.models import IdempotencyRecord

MAX_KEY_LENGTH = 255
Operation = Callable[[Session], tuple[int, dict[str, Any]]]


@dataclass(frozen=True, slots=True)
class IdempotentResult:
    status: int
    body: dict[str, Any]
    replayed: bool


#: Scopes embed resource ids; metric labels must not (one series per id).
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def fingerprint(scope: str, payload: Any) -> str:
    """Stable hash of a request: same scope and same JSON payload give the same hash."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(f"{scope}\n{canonical}".encode()).hexdigest()


def _lookup(db: Database, owner: str, scope: str, key: str) -> IdempotencyRecord | None:
    with db.session() as s:
        return s.get(IdempotencyRecord, (owner, scope, key))


def _replay(record: IdempotencyRecord, request_hash: str, key: str) -> IdempotentResult:
    if record.request_hash != request_hash:
        raise IdempotencyKeyReused(
            f"idempotency key {key!r} was already used with a different request body"
        )
    metrics.IDEMPOTENT_REPLAYS.labels(_UUID.sub("{id}", record.scope)).inc()
    return IdempotentResult(record.response_status, record.response_body, replayed=True)


def execute(
    db: Database,
    *,
    scope: str,
    key: str | None,
    request_hash: str,
    operation: Operation,
    owner: str = "",
) -> IdempotentResult:
    """Run ``operation`` at most once per ``(owner, scope, key)`` and return its response.

    ``owner`` is the calling API key: each client has its own key space, as at Stripe, so
    one client can never be served another client's stored response.
    """
    if key is None:
        status, body = db.transact(operation)
        return IdempotentResult(status, body, replayed=False)
    if not key or len(key) > MAX_KEY_LENGTH:
        raise ValidationFailed(f"Idempotency-Key must be 1-{MAX_KEY_LENGTH} characters")

    existing = _lookup(db, owner, scope, key)
    if existing is not None:
        return _replay(existing, request_hash, key)

    def tx(s: Session) -> tuple[int, dict[str, Any]]:
        # Claim the key first: concurrent duplicates queue behind this row.
        s.add(
            IdempotencyRecord(
                owner=owner,
                scope=scope,
                key=key,
                request_hash=request_hash,
                response_status=0,
                response_body={},
            )
        )
        s.flush()
        status, body = operation(s)
        s.execute(
            update(IdempotencyRecord)
            .where(
                IdempotencyRecord.owner == owner,
                IdempotencyRecord.scope == scope,
                IdempotencyRecord.key == key,
            )
            .values(response_status=status, response_body=body)
        )
        return status, body

    try:
        status, body = db.transact(tx)
    except IntegrityError as exc:
        if sqlstate(exc) != "23505" or "idempotency_keys" not in str(exc.orig):
            raise
        winner = _lookup(db, owner, scope, key)
        if winner is None:  # pragma: no cover - the winner committed, so it must exist
            raise
        return _replay(winner, request_hash, key)
    return IdempotentResult(status, body, replayed=False)


def purge_expired(s: Session, *, older_than: dt.timedelta) -> int:
    """Delete idempotency records past their retention window; returns how many."""
    cutoff = dt.datetime.now(dt.UTC) - older_than
    result = s.execute(delete(IdempotencyRecord).where(IdempotencyRecord.created_at < cutoff))
    return int(getattr(result, "rowcount", 0) or 0)
