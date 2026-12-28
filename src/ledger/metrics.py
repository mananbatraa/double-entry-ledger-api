"""Prometheus metrics.

Three sources feed ``/metrics``:

* **Request metrics** (count and latency by route template) from :class:`HttpMetrics`, a
  pure ASGI middleware.
* **Business counters** (entries posted, money moved, webhook events, reconciliations,
  idempotent replays, transaction retries). Counters that describe what a transaction did
  are queued on the session with :func:`on_commit` and only applied once the transaction
  commits, so a rolled-back or retried transaction never counts twice.
* **Queue state** read from Postgres at scrape time by :class:`LedgerStateCollector`
  (webhook backlog, delivery lag, disabled endpoints, pending and overdue
  holds). Every API replica reports the same values, so alert rules aggregate them with ``max``.

The API runs several uvicorn worker processes. When ``PROMETHEUS_MULTIPROC_DIR`` is set
(``ledger serve --workers N`` sets it), counters and histograms are written to per-process
files there and :func:`render` merges them, so a scrape sees the whole server and not the
one process that happened to answer it.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    REGISTRY,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    disable_created_metrics,
    generate_latest,
    multiprocess,
)
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import Collector
from sqlalchemy import event, text
from sqlalchemy.orm import Session

if TYPE_CHECKING:
    from prometheus_client.metrics_core import Metric
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

    from ledger.db import Database

MULTIPROC_ENV = "PROMETHEUS_MULTIPROC_DIR"
_PENDING = "ledger.metrics.pending"

# No ``*_created`` series: they double the series count and nothing here queries them.
disable_created_metrics()  # type: ignore[no-untyped-call]

# Latency buckets for a ledger API: most requests are one short transaction.
_LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)

# ------------------------------------------------------------------------------ HTTP
HTTP_REQUESTS = Counter(
    "ledger_http_requests_total",
    "HTTP requests handled, by route template and status code.",
    ["method", "route", "status"],
)
AUTH_FAILURES = Counter(
    "ledger_auth_failures_total",
    "Requests refused by authentication or authorization, by reason (missing, malformed, "
    "unknown, revoked, expired, insufficient_scope).",
    ["reason"],
)
HTTP_LATENCY = Histogram(
    "ledger_http_request_duration_seconds",
    "HTTP request latency, by route template.",
    ["method", "route"],
    buckets=_LATENCY_BUCKETS,
)

# ---------------------------------------------------------------------------- ledger
ENTRIES = Counter(
    "ledger_entries_total",
    "Journal entries committed, by kind (posted or reversal).",
    ["kind"],
)
VOLUME = Counter(
    "ledger_volume_minor_units_total",
    "Money moved by committed entries (sum of debits), in the currency's minor unit.",
    ["currency"],
)
EVENTS = Counter(
    "ledger_events_total",
    "Webhook events committed to the outbox, by type.",
    ["type"],
)
HOLDS = Counter(
    "ledger_holds_total",
    "Authorization hold transitions committed, by event (created, captured, voided, expired).",
    ["event"],
)
IDEMPOTENT_REPLAYS = Counter(
    "ledger_idempotent_replays_total",
    "Requests answered from a stored idempotency record instead of running again.",
    ["scope"],
)
TX_RETRIES = Counter(
    "ledger_tx_retries_total",
    "Transactions re-run after a serialization failure or deadlock, by SQLSTATE.",
    ["sqlstate"],
)
TX_RETRIES_EXHAUSTED = Counter(
    "ledger_tx_retries_exhausted_total",
    "Transactions that still conflicted after the last retry (the client got a 503).",
    ["sqlstate"],
)
RECONCILIATIONS = Counter(
    "ledger_reconciliations_total",
    "Statement reconciliation runs committed, by status (reconciled or exceptions).",
    ["status"],
)
RECONCILIATION_ITEMS = Counter(
    "ledger_reconciliation_items_total",
    "Reconciliation items produced, by kind (matched, amount_mismatch, statement_only, "
    "ledger_only).",
    ["kind"],
)

# -------------------------------------------------------------------------- webhooks
WEBHOOK_ATTEMPTS = Counter(
    "ledger_webhook_attempts_total",
    "Webhook delivery attempts by the worker, by outcome: success, http_error (non-2xx), "
    "network_error (no response).",
    ["outcome"],
)
WEBHOOK_SETTLED = Counter(
    "ledger_webhook_deliveries_settled_total",
    "Deliveries that reached a final state, by status (succeeded or dead) and reason.",
    ["status", "reason"],
)
WEBHOOK_STALE = Counter(
    "ledger_webhook_stale_results_total",
    "Attempt results dropped because another worker took the delivery over after the "
    "lease expired.",
)
WEBHOOK_CIRCUIT_TRANSITIONS = Counter(
    "ledger_webhook_circuit_transitions_total",
    "Endpoint circuit breaker transitions: to=open (tripped, or a failed half-open "
    "probe) and to=closed (an attempt succeeded again).",
    ["to"],
)
WEBHOOK_ATTEMPT_LATENCY = Histogram(
    "ledger_webhook_attempt_duration_seconds",
    "Time for one webhook POST, including connection setup.",
    buckets=_LATENCY_BUCKETS,
)
WORKER_LAST_POLL = Gauge(
    "ledger_webhook_worker_last_poll_timestamp_seconds",
    "Unix time the worker last finished polling the queue.",
    multiprocess_mode="max",
)
WORKER_ERRORS = Counter(
    "ledger_webhook_worker_errors_total",
    "Worker iterations that failed with an exception.",
)


# --------------------------------------------------------------- commit-time counters
def on_commit(s: Session, callback: Callable[[], None]) -> None:
    """Run ``callback`` after the session's current transaction commits; drop it on
    rollback. Transactions that :meth:`Database.transact` retries count once."""
    s.info.setdefault(_PENDING, []).append(callback)


@event.listens_for(Session, "after_commit")
def _flush_pending(s: Session) -> None:
    for callback in s.info.pop(_PENDING, ()):
        callback()


@event.listens_for(Session, "after_rollback")
def _drop_pending(s: Session) -> None:
    s.info.pop(_PENDING, None)


def count(s: Session, counter: Counter, value: float = 1, **labels: str) -> None:
    """Increment ``counter`` by ``value`` once the transaction commits."""
    child = counter.labels(**labels) if labels else counter
    on_commit(s, lambda: child.inc(value))


# --------------------------------------------------------------------- HTTP middleware
class HttpMetrics:
    """Pure ASGI middleware: request count and latency, labelled by route *template*
    (``/v1/accounts/{account_id}``) so ids never explode label cardinality."""

    def __init__(self, app: ASGIApp, *, skip: Iterable[str] = ("/metrics",)) -> None:
        self.app = app
        self.skip = frozenset(skip)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in self.skip:
            await self.app(scope, receive, send)
            return
        status = 500  # an exception that escapes every handler ends as a 500
        start = time.perf_counter()

        async def send_wrapper(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = int(message["status"])
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            route = scope.get("route")
            # Unmatched paths share one label value instead of one per URL probed.
            template = getattr(route, "path", None) or "unmatched"
            method = scope["method"]
            HTTP_LATENCY.labels(method, template).observe(time.perf_counter() - start)
            HTTP_REQUESTS.labels(method, template, str(status)).inc()


# ------------------------------------------------------------------- scrape-time state
_STATE_SQL = text(
    """
    SELECT
      count(*) AS pending,
      count(*) FILTER (WHERE ready) AS due,
      count(*) FILTER (WHERE d.next_attempt_at <= now() AND NOT ready) AS held,
      coalesce(extract(epoch FROM now() - min(d.created_at)), 0) AS oldest_pending,
      coalesce(extract(epoch FROM now() - min(d.next_attempt_at) FILTER (WHERE ready)), 0) AS lag
    FROM webhook_deliveries d
    JOIN webhook_endpoints e ON e.id = d.endpoint_id
    CROSS JOIN LATERAL (
      SELECT d.next_attempt_at <= now()
             AND (e.circuit_open_until IS NULL OR e.circuit_open_until <= now()) AS ready
    ) r
    WHERE d.status = 'pending'
    """
)
_ENDPOINTS_SQL = text(
    """
    SELECT enabled, count(*), count(*) FILTER (WHERE enabled AND circuit_open_until IS NOT NULL)
    FROM webhook_endpoints GROUP BY enabled
    """
)

_HOLDS_SQL = text(
    """
    SELECT count(*) AS pending,
           greatest(coalesce(extract(epoch FROM now() - min(expires_at)), 0), 0) AS overdue
    FROM holds WHERE status = 'pending'
    """
)


class LedgerStateCollector(Collector):
    """Reads queue state from Postgres on every scrape (one short read-only transaction
    over the partial index of pending deliveries)."""

    def __init__(self, db: Database, *, timeout_ms: int = 2000) -> None:
        self.db = db
        self.timeout_ms = timeout_ms

    def collect(self) -> Iterable[Metric]:
        up = GaugeMetricFamily(
            "ledger_state_scrape_success",
            "1 if the scrape-time database queries succeeded.",
        )
        start = time.perf_counter()
        try:
            with self.db.session() as s, s.begin():
                s.execute(text(f"SET LOCAL statement_timeout = {int(self.timeout_ms)}"))
                s.execute(text("SET TRANSACTION READ ONLY"))
                q = s.execute(_STATE_SQL).one()
                holds = s.execute(_HOLDS_SQL).one()
                endpoints: dict[bool, int] = {}
                tripped = 0
                for enabled, n, open_ in s.execute(_ENDPOINTS_SQL):
                    endpoints[bool(enabled)] = int(n)
                    tripped += int(open_)
        except Exception:  # a broken scrape must still report that it is broken
            up.add_metric([], 0)
            yield up
            return
        up.add_metric([], 1)
        yield up
        yield _gauge(
            "ledger_state_scrape_duration_seconds",
            "Time the scrape-time database queries took.",
            time.perf_counter() - start,
        )
        yield _gauge(
            "ledger_webhook_pending_deliveries",
            "Deliveries not yet settled (waiting for backoff, due, or in flight).",
            q.pending,
        )
        yield _gauge(
            "ledger_webhook_due_deliveries",
            "Pending deliveries whose next attempt time has passed and whose endpoint's "
            "circuit is not open (the worker's backlog).",
            q.due,
        )
        yield _gauge(
            "ledger_webhook_held_deliveries",
            "Due deliveries held back because their endpoint's circuit is open (they spend "
            "no attempts and are not counted as backlog).",
            q.held,
        )
        yield _gauge(
            "ledger_webhook_open_circuits",
            "Enabled endpoints whose circuit breaker is tripped (open or half-open).",
            tripped,
        )
        yield _gauge(
            "ledger_webhook_oldest_pending_age_seconds",
            "Age of the oldest unsettled delivery (0 when none): how long a receiver has "
            "gone without an event.",
            float(q.oldest_pending),
        )
        yield _gauge(
            "ledger_webhook_delivery_lag_seconds",
            "How overdue the most overdue due delivery is, excluding deliveries held by an "
            "open circuit (0 when none): the worker is not keeping up.",
            float(q.lag),
        )
        yield _gauge(
            "ledger_holds_pending", "Authorization holds currently reserving funds.", holds.pending
        )
        yield _gauge(
            "ledger_hold_expiry_lag_seconds",
            "How long ago the most overdue pending hold should have expired (0 when none): "
            "the expiry sweeper is not running or not keeping up.",
            float(holds.overdue),
        )
        fam = GaugeMetricFamily(
            "ledger_webhook_endpoints", "Webhook endpoints, by enabled flag.", labels=["enabled"]
        )
        for enabled in (True, False):
            fam.add_metric([str(enabled).lower()], endpoints.get(enabled, 0))
        yield fam


def _gauge(name: str, doc: str, value: Any) -> GaugeMetricFamily:
    return GaugeMetricFamily(name, doc, value=float(value))


# ------------------------------------------------------------------------- exposition
def render(db: Database | None = None) -> tuple[bytes, str]:
    """Return the exposition text and content type for a ``/metrics`` response."""
    if os.environ.get(MULTIPROC_ENV):
        base = CollectorRegistry()
        multiprocess.MultiProcessCollector(base)  # type: ignore[no-untyped-call]
    else:
        base = REGISTRY
    out = generate_latest(base)
    if db is not None:
        state = CollectorRegistry(auto_describe=False)
        state.register(LedgerStateCollector(db))
        out += generate_latest(state)
    return out, CONTENT_TYPE_LATEST


def prepare_multiprocess_dir(path: str) -> None:
    """Empty ``path`` (stale files from a previous run would be summed in) and point
    ``PROMETHEUS_MULTIPROC_DIR`` at it for the worker processes about to start."""
    os.makedirs(path, exist_ok=True)
    for name in os.listdir(path):
        if name.endswith(".db"):
            os.remove(os.path.join(path, name))
    os.environ[MULTIPROC_ENV] = path
