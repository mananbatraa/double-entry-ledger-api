"""Delivery worker: claim due deliveries, POST them signed, record the outcome.

Claiming uses ``SELECT ... FOR UPDATE SKIP LOCKED`` so any number of workers can share
the queue without handing the same delivery to two of them. A claim does not hold the
row lock during the HTTP call. Instead it bumps ``attempts`` and pushes
``next_attempt_at`` one lease into the future, then commits; the result is recorded in a
second short transaction. If a worker dies mid-send, the lease runs out and another
worker picks the delivery up again, so delivery is *at least once*: receivers dedupe on
the ``Ledger-Event-Id`` header. The attempt number doubles as a fencing token: a worker
whose lease expired cannot overwrite the state written by the worker that took over.
"""

from __future__ import annotations

import json
import logging
import random
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import httpx
from sqlalchemy import Select, and_, case, func, or_, select, true, update
from sqlalchemy.orm import Session, aliased

from ledger import __version__, metrics
from ledger.config import Settings
from ledger.db import Database
from ledger.domain import DeliveryStatus
from ledger.models import WebhookAttempt, WebhookDelivery, WebhookEndpoint
from ledger.webhooks.payloads import envelope
from ledger.webhooks.service import active_secrets, disable_endpoint
from ledger.webhooks.signing import SIGNATURE_HEADER, sign

log = logging.getLogger(__name__)

USER_AGENT = f"ledger-webhooks/{__version__}"
SNIPPET = 1000  # characters of response body / error kept per attempt


@dataclass(frozen=True, slots=True)
class Claim:
    delivery_id: uuid.UUID
    attempt: int
    max_attempts: int
    endpoint_id: uuid.UUID
    url: str
    secrets: tuple[str, ...]
    event_id: uuid.UUID
    event_type: str
    body: bytes
    #: The half-open circuit's single trial request for its endpoint.
    probe: bool = False


@dataclass(frozen=True, slots=True)
class Outcome:
    status_code: int | None
    error: str | None
    response_body: str | None
    duration_ms: int
    retry_after: float | None = None

    @property
    def ok(self) -> bool:
        return self.status_code is not None and 200 <= self.status_code < 300


def backoff(
    attempt: int,
    *,
    base: float,
    cap: float,
    rand: Callable[[], float] = random.random,
) -> float:
    """Delay before the attempt after ``attempt`` (1-based): exponential, equal jitter.

    Half the delay is fixed and half random, so retries spread out without the
    near-zero waits that full jitter can produce.
    """
    d = min(cap, base * 2.0 ** (attempt - 1))
    return d / 2 + rand() * d / 2


def _retry_after(response: httpx.Response) -> float | None:
    if response.status_code not in (429, 503):
        return None
    raw = response.headers.get("Retry-After", "")
    try:
        return max(0.0, float(raw))
    except ValueError:
        return None  # HTTP-date form is not worth supporting here


def _due_ids(settings: Settings) -> Select[tuple[uuid.UUID]]:
    """Ids of claimable deliveries: each endpoint's oldest due rows, a fair share each.

    For every endpoint a LATERAL subquery takes at most ``webhook_max_per_endpoint`` of
    its due deliveries (only one, the probe, when its circuit is half-open), walking the
    per-endpoint partial index. Endpoints whose circuit is open are skipped entirely:
    their deliveries wait without spending attempts. Disabled endpoints stay visible so
    stray rows queued for them get settled.
    """
    e = WebhookEndpoint
    d = aliased(WebhookDelivery)
    tripped = e.circuit_open_until.is_not(None)
    share = case((and_(e.enabled, tripped), 1), else_=settings.webhook_max_per_endpoint)
    per_endpoint = (
        select(d.id)
        .where(
            d.endpoint_id == e.id,
            d.status == DeliveryStatus.PENDING,
            d.next_attempt_at <= func.now(),
        )
        .order_by(d.next_attempt_at, d.created_at, d.id)
        .limit(share)
        .correlate(e)
        .lateral()
    )
    return (
        select(per_endpoint.c.id)
        .select_from(e)
        .join(per_endpoint, true())
        .where(or_(~e.enabled, ~tripped, e.circuit_open_until <= func.now()))
    )


def _take_probe(s: Session, endpoint_id: uuid.UUID, lease: float) -> bool:
    """Claim the single half-open probe slot of a tripped endpoint.

    The conditional UPDATE serialises competing workers on the endpoint row: the first
    pushes ``circuit_open_until`` one lease ahead (so nobody else probes meanwhile), and
    the others re-check the condition after it commits, find it false and back off.
    """
    result = s.execute(
        update(WebhookEndpoint)
        .where(
            WebhookEndpoint.id == endpoint_id,
            WebhookEndpoint.circuit_open_until <= func.now(),
        )
        .values(circuit_open_until=func.now() + func.make_interval(0, 0, 0, 0, 0, 0, lease))
        .execution_options(synchronize_session=False)
    )
    return bool(getattr(result, "rowcount", 0))


def claim(db: Database, settings: Settings, *, limit: int | None = None) -> list[Claim]:
    """Take up to ``limit`` due deliveries and lease them to this worker.

    Fairness: no endpoint gets more than ``webhook_max_per_endpoint`` rows of a batch,
    and endpoints with an open circuit get none (see :func:`_due_ids`).
    """
    n = limit or settings.webhook_batch_size

    def tx(s: Session) -> list[Claim]:
        claims: list[Claim] = []
        # Loop so a batch made up only of rows for disabled endpoints (which are settled
        # here as dead) does not look like an empty queue to the caller. Stop as soon as
        # a pass settles nothing, or rows we skipped would be selected forever.
        progressed = True
        while not claims and progressed:
            progressed = False
            rows = list(
                s.scalars(
                    select(WebhookDelivery)
                    .where(
                        WebhookDelivery.id.in_(_due_ids(settings)),
                        # Repeated on the locked row itself: if another worker leased
                        # this row after our snapshot, Postgres re-checks these columns
                        # on the new row version (the subquery is not re-run) and drops
                        # it. Without them two workers could send the same delivery.
                        WebhookDelivery.status == DeliveryStatus.PENDING,
                        WebhookDelivery.next_attempt_at <= func.now(),
                    )
                    # Ties go by creation time (then id, so the order is stable).
                    .order_by(
                        WebhookDelivery.next_attempt_at,
                        WebhookDelivery.created_at,
                        WebhookDelivery.id,
                    )
                    .limit(n)
                    .with_for_update(skip_locked=True, of=WebhookDelivery)
                    .execution_options(populate_existing=True)
                ).unique()
            )
            for d in rows:
                endpoint: WebhookEndpoint = d.endpoint
                if not endpoint.enabled:
                    d.status = DeliveryStatus.DEAD
                    d.last_error = f"endpoint disabled: {endpoint.disabled_reason or 'unknown'}"
                    metrics.count(
                        s, metrics.WEBHOOK_SETTLED, status="dead", reason="endpoint_disabled"
                    )
                    progressed = True
                    continue
                if endpoint.circuit_open_until is not None and not _take_probe(
                    s, endpoint.id, settings.webhook_lease_seconds
                ):
                    continue  # another worker is probing this endpoint right now
                d.attempts += 1
                d.next_attempt_at = func.now() + func.make_interval(
                    0, 0, 0, 0, 0, 0, settings.webhook_lease_seconds
                )
                body = json.dumps(envelope(d.event), separators=(",", ":"), sort_keys=True)
                claims.append(
                    Claim(
                        delivery_id=d.id,
                        attempt=d.attempts,
                        max_attempts=d.max_attempts,
                        endpoint_id=endpoint.id,
                        url=endpoint.url,
                        secrets=tuple(active_secrets(endpoint)),
                        event_id=d.event.id,
                        event_type=d.event.type,
                        body=body.encode(),
                        probe=endpoint.circuit_open_until is not None,
                    )
                )
            s.flush()
        return claims

    return db.transact(tx)


def send(c: Claim, client: httpx.Client) -> Outcome:
    headers = {
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
        "Ledger-Event-Id": str(c.event_id),
        "Ledger-Event-Type": c.event_type,
        "Ledger-Delivery-Id": str(c.delivery_id),
        "Ledger-Delivery-Attempt": str(c.attempt),
        SIGNATURE_HEADER: sign(c.secrets, c.body),
    }
    start = time.perf_counter()
    try:
        r = client.post(c.url, content=c.body, headers=headers)
    except httpx.HTTPError as exc:
        elapsed = time.perf_counter() - start
        metrics.WEBHOOK_ATTEMPT_LATENCY.observe(elapsed)
        ms = int(elapsed * 1000)
        return Outcome(None, f"{type(exc).__name__}: {exc}"[:SNIPPET], None, ms)
    elapsed = time.perf_counter() - start
    metrics.WEBHOOK_ATTEMPT_LATENCY.observe(elapsed)
    ms = int(elapsed * 1000)
    error = None if 200 <= r.status_code < 300 else f"HTTP {r.status_code}"
    return Outcome(r.status_code, error, r.text[:SNIPPET], ms, _retry_after(r))


def record(db: Database, settings: Settings, c: Claim, o: Outcome) -> DeliveryStatus | None:
    """Store one attempt; see :func:`record_batch`."""
    return record_batch(db, settings, [(c, o)])[0]


def record_batch(
    db: Database, settings: Settings, results: Sequence[tuple[Claim, Outcome]]
) -> list[DeliveryStatus | None]:
    """Store a batch of attempts and move each delivery on, in one transaction.

    Returns each delivery's new status, or ``None`` where another worker took the delivery
    over after this worker's lease expired (the attempt is logged but changes nothing).
    """
    if not results:
        return []

    def tx(s: Session) -> list[DeliveryStatus | None]:
        s.add_all(
            WebhookAttempt(
                delivery_id=c.delivery_id,
                attempt=c.attempt,
                status_code=o.status_code,
                error=o.error,
                response_body=o.response_body,
                duration_ms=o.duration_ms,
            )
            for c, o in results
        )
        ids = sorted({c.delivery_id for c, _ in results})
        rows = {
            d.id: d
            for d in s.scalars(
                select(WebhookDelivery)
                .where(WebhookDelivery.id.in_(ids))
                .order_by(WebhookDelivery.id)  # one lock order: no deadlocks between workers
                .with_for_update(of=WebhookDelivery)
                .execution_options(populate_existing=True)
            ).unique()
        }
        # Endpoints next, also in one order. The 410 path and the circuit update below
        # both change them; locking them all up front keeps the lock order fixed.
        endpoint_ids = sorted({c.endpoint_id for c, _ in results})
        endpoints = {
            e.id: e
            for e in s.scalars(
                select(WebhookEndpoint)
                .where(WebhookEndpoint.id.in_(endpoint_ids))
                .order_by(WebhookEndpoint.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        }
        statuses = [_apply(s, settings, rows[c.delivery_id], c, o) for c, o in results]
        tally: dict[uuid.UUID, list[tuple[Claim, Outcome]]] = {}
        for (c, o), st in zip(results, statuses, strict=True):
            if st is not None and o.status_code != 410:  # 410 already disabled it
                tally.setdefault(c.endpoint_id, []).append((c, o))
        for endpoint_id, attempts in tally.items():
            _update_circuit(s, settings, endpoints[endpoint_id], attempts)
        return statuses

    return db.transact(tx)


def circuit_cooldown(opens: int, *, base: float, cap: float) -> float:
    """Wait after the circuit opens for the ``opens``-th time in a row (1 = the first
    trip): ``base``, doubled per failed probe since, capped."""
    return min(cap, base * 2.0 ** min(max(opens - 1, 0), 30))


def _update_circuit(
    s: Session,
    settings: Settings,
    e: WebhookEndpoint,
    attempts: Sequence[tuple[Claim, Outcome]],
) -> None:
    """Feed one batch's results for an endpoint into its circuit breaker.

    Attempts in a batch ran concurrently, so their order means nothing: any success
    shows the receiver is up and closes the circuit; otherwise every failure counts.
    A failed probe re-opens the circuit with a doubled cooldown. Failures of attempts
    that were already in flight when the circuit opened only add to the count: they
    neither extend the cooldown nor count as another trip.
    """
    if not e.enabled:
        return
    if any(o.ok for _, o in attempts):
        if e.circuit_open_until is not None:
            metrics.count(s, metrics.WEBHOOK_CIRCUIT_TRANSITIONS, to="closed")
            log.info("circuit closed for endpoint %s", e.id)
        e.consecutive_failures = 0
        e.circuit_open_count = 0
        e.circuit_open_until = None
        return
    e.consecutive_failures += len(attempts)
    threshold = settings.webhook_circuit_failure_threshold
    if threshold == 0 or e.consecutive_failures < threshold:
        return
    if e.circuit_open_until is not None and not any(c.probe for c, _ in attempts):
        return  # stragglers from before the trip
    e.circuit_open_count += 1
    cooldown = circuit_cooldown(
        e.circuit_open_count,
        base=settings.webhook_circuit_cooldown_seconds,
        cap=settings.webhook_circuit_cooldown_max_seconds,
    )
    e.circuit_open_until = func.now() + func.make_interval(0, 0, 0, 0, 0, 0, cooldown)
    metrics.count(s, metrics.WEBHOOK_CIRCUIT_TRANSITIONS, to="open")
    log.warning(
        "circuit open for endpoint %s after %d consecutive failures; holding deliveries %.0fs",
        e.id,
        e.consecutive_failures,
        cooldown,
    )


def _apply(
    s: Session, settings: Settings, d: WebhookDelivery, c: Claim, o: Outcome
) -> DeliveryStatus | None:
    if d.attempts != c.attempt or d.status is not DeliveryStatus.PENDING:
        log.warning(
            "stale result for delivery %s attempt %d (now attempt %d, %s); not applied",
            c.delivery_id,
            c.attempt,
            d.attempts,
            d.status,
        )
        return None
    d.last_status_code = o.status_code
    d.last_error = o.error
    if o.ok:
        d.status = DeliveryStatus.SUCCEEDED
        d.delivered_at = func.now()
    elif o.status_code == 410:
        # The receiver says this URL is gone for good: stop sending anything to it.
        d.status = DeliveryStatus.DEAD
        s.flush()  # this delivery is settled before the endpoint's queue is cancelled
        endpoint = s.scalar(
            select(WebhookEndpoint)
            .where(WebhookEndpoint.id == d.endpoint_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        assert endpoint is not None
        if endpoint.enabled:
            disable_endpoint(s, endpoint, "receiver answered 410 Gone")
    elif c.attempt >= d.max_attempts:
        d.status = DeliveryStatus.DEAD
    else:
        delay = backoff(
            c.attempt,
            base=settings.webhook_backoff_base_seconds,
            cap=settings.webhook_backoff_max_seconds,
        )
        if o.retry_after is not None:
            delay = min(max(delay, o.retry_after), settings.webhook_backoff_max_seconds)
        d.next_attempt_at = func.now() + func.make_interval(0, 0, 0, 0, 0, 0, delay)
    return d.status


def _observe(o: Outcome, status: DeliveryStatus | None) -> None:
    """Count one attempt and, if it settled the delivery, why."""
    if o.ok:
        outcome = "success"
    elif o.status_code is None:
        outcome = "network_error"
    else:
        outcome = "http_error"
    metrics.WEBHOOK_ATTEMPTS.labels(outcome).inc()
    if status is None:
        metrics.WEBHOOK_STALE.inc()
    elif status is DeliveryStatus.SUCCEEDED:
        metrics.WEBHOOK_SETTLED.labels("succeeded", "delivered").inc()
    elif status is DeliveryStatus.DEAD:
        reason = "gone" if o.status_code == 410 else "attempts_exhausted"
        metrics.WEBHOOK_SETTLED.labels("dead", reason).inc()


def make_client(settings: Settings, transport: httpx.BaseTransport | None = None) -> httpx.Client:
    return httpx.Client(
        timeout=settings.webhook_timeout_seconds,
        follow_redirects=False,  # a redirect is a misconfiguration, not a delivery
        transport=transport,
    )


class Worker:
    def __init__(self, db: Database, settings: Settings, client: httpx.Client) -> None:
        self.db = db
        self.settings = settings
        self.client = client
        self._pool = ThreadPoolExecutor(
            max_workers=settings.webhook_batch_size, thread_name_prefix="webhook"
        )

    def run_once(self) -> list[DeliveryStatus | None]:
        """Claim one batch, send it concurrently, record all outcomes in one transaction;
        returns each delivery's new status."""
        claims = claim(self.db, self.settings)
        if not claims:
            return []
        outcomes = list(self._pool.map(lambda c: send(c, self.client), claims))
        statuses = record_batch(self.db, self.settings, list(zip(claims, outcomes, strict=True)))
        for c, o, st in zip(claims, outcomes, statuses, strict=True):
            _observe(o, st)
            level = logging.DEBUG if o.ok else logging.INFO
            log.log(
                level,
                "delivery %s attempt %d/%d -> %s (%s, %d ms)",
                c.delivery_id,
                c.attempt,
                c.max_attempts,
                st,
                o.status_code or o.error,
                o.duration_ms,
            )
        ok = sum(o.ok for o in outcomes)
        log.info("sent %d webhook(s): %d ok, %d failed", len(claims), ok, len(claims) - ok)
        return statuses

    def run_forever(self, stop: threading.Event) -> None:
        log.info("webhook worker started")
        while not stop.is_set():
            try:
                done = self.run_once()
            except Exception:
                log.exception("webhook worker iteration failed")
                metrics.WORKER_ERRORS.inc()
                done = []
            metrics.WORKER_LAST_POLL.set_to_current_time()
            if not done:
                stop.wait(self.settings.webhook_poll_interval_seconds)
        log.info("webhook worker stopped")

    def close(self) -> None:
        self._pool.shutdown(wait=True)
