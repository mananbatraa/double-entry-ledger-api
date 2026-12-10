"""Engine, sessions and a transaction runner that retries transient conflicts."""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TypeVar

from sqlalchemy import Engine, create_engine
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from ledger import metrics
from ledger.config import Settings

log = logging.getLogger(__name__)
T = TypeVar("T")

#: SQLSTATEs that mean "the transaction lost a race; running it again may succeed".
RETRYABLE_SQLSTATES = frozenset({"40001", "40P01"})  # serialization_failure, deadlock_detected


def sqlstate(exc: BaseException) -> str | None:
    orig = getattr(exc, "orig", None)
    return getattr(orig, "sqlstate", None)


def is_retryable(exc: BaseException) -> bool:
    return isinstance(exc, DBAPIError) and sqlstate(exc) in RETRYABLE_SQLSTATES


class Database:
    def __init__(self, settings: Settings, engine: Engine | None = None) -> None:
        self.settings = settings
        self.engine = engine or create_engine(
            settings.database_url,
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
            pool_pre_ping=True,
        )
        # Services that need configuration (e.g. the webhook outbox) read it from s.info.
        self.sessions = sessionmaker(
            self.engine, expire_on_commit=False, info={"settings": settings}
        )

    @contextmanager
    def session(self) -> Iterator[Session]:
        with self.sessions() as s:
            yield s

    def transact(self, fn: Callable[[Session], T], *, retries: int | None = None) -> T:
        """Run ``fn`` in one transaction, retrying on serialization failure or deadlock.

        ``fn`` must be safe to re-run from scratch: everything it did is rolled back
        before each retry.
        """
        attempts = (self.settings.tx_max_retries if retries is None else retries) + 1
        for attempt in range(1, attempts + 1):
            try:
                with self.sessions() as s, s.begin():
                    return fn(s)
            except DBAPIError as exc:
                if not is_retryable(exc):
                    raise
                code = sqlstate(exc) or "unknown"
                if attempt == attempts:
                    metrics.TX_RETRIES_EXHAUSTED.labels(code).inc()
                    raise
                metrics.TX_RETRIES.labels(code).inc()
                delay = min(0.2, 0.005 * 2**attempt) * random.uniform(0.5, 1.5)  # noqa: S311
                log.info("retrying transaction (sqlstate %s, attempt %d)", sqlstate(exc), attempt)
                time.sleep(delay)
        raise AssertionError("unreachable")  # pragma: no cover

    def dispose(self) -> None:
        self.engine.dispose()
