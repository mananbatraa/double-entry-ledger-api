"""Webhook endpoints and the event outbox.

:func:`emit` is called *inside* the transaction that changes the ledger. It writes the
event and one delivery row per subscribed endpoint, so an event exists if and only if the
change committed: no dual write, nothing lost if the process dies right after commit, and
nothing announced for a change that rolled back. The worker sends the deliveries later.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from ledger import metrics
from ledger.domain import DeliveryStatus, EventType
from ledger.errors import Conflict, NotFound, ValidationFailed
from ledger.models import WebhookDelivery, WebhookEndpoint, WebhookEvent
from ledger.webhooks.signing import generate_secret

DEFAULT_MAX_ATTEMPTS = 8

#: Types an endpoint can subscribe to (``ping`` is only ever sent on request).
SUBSCRIBABLE = frozenset(t.value for t in EventType if t is not EventType.PING)


def validate_url(url: str, *, allow_http: bool) -> str:
    parts = urlsplit(url)
    allowed = {"https", "http"} if allow_http else {"https"}
    if parts.scheme not in allowed:
        raise ValidationFailed(
            "webhook URL must use https"
            + (" or http" if allow_http else " (set LEDGER_WEBHOOK_ALLOW_HTTP for local http)")
        )
    if not parts.hostname:
        raise ValidationFailed("webhook URL has no host")
    if parts.username or parts.password:
        raise ValidationFailed("webhook URL must not embed credentials")
    return url


def validate_event_types(types: Sequence[str]) -> list[str]:
    unknown = sorted(set(types) - SUBSCRIBABLE)
    if unknown:
        raise ValidationFailed(
            f"unknown event type(s): {', '.join(unknown)}", allowed=sorted(SUBSCRIBABLE)
        )
    return sorted(set(types))


# --------------------------------------------------------------------------- endpoints


def create_endpoint(
    s: Session,
    *,
    url: str,
    allow_http: bool,
    description: str = "",
    event_types: Sequence[str] = (),
) -> WebhookEndpoint:
    endpoint = WebhookEndpoint(
        id=uuid.uuid4(),
        url=validate_url(url, allow_http=allow_http),
        description=description,
        event_types=validate_event_types(event_types),
        enabled=True,
        secret=generate_secret(),
    )
    s.add(endpoint)
    s.flush()
    return endpoint


def get_endpoint(s: Session, endpoint_id: uuid.UUID, *, lock: bool = False) -> WebhookEndpoint:
    q = select(WebhookEndpoint).where(WebhookEndpoint.id == endpoint_id)
    if lock:
        q = q.with_for_update().execution_options(populate_existing=True)
    endpoint = s.scalar(q)
    if endpoint is None:
        raise NotFound(f"webhook endpoint {endpoint_id} not found")
    return endpoint


def list_endpoints(s: Session) -> list[WebhookEndpoint]:
    return list(s.scalars(select(WebhookEndpoint).order_by(WebhookEndpoint.created_at)))


def update_endpoint(
    s: Session,
    endpoint_id: uuid.UUID,
    *,
    allow_http: bool,
    url: str | None = None,
    description: str | None = None,
    event_types: Sequence[str] | None = None,
    enabled: bool | None = None,
) -> WebhookEndpoint:
    e = get_endpoint(s, endpoint_id, lock=True)
    if url is not None and url != e.url:
        e.url = validate_url(url, allow_http=allow_http)
        _close_circuit(e)  # a new URL has no failure history
    if description is not None:
        e.description = description
    if event_types is not None:
        e.event_types = validate_event_types(event_types)
    if enabled is not None and enabled != e.enabled:
        if enabled:
            e.enabled = True
            e.disabled_reason = None
            _close_circuit(e)
        else:
            disable_endpoint(s, e, "disabled by API")
    s.flush()
    return e


def _close_circuit(e: WebhookEndpoint) -> None:
    e.consecutive_failures = 0
    e.circuit_open_count = 0
    e.circuit_open_until = None


def reset_circuit(s: Session, endpoint_id: uuid.UUID) -> WebhookEndpoint:
    """Close an endpoint's circuit now (the operator fixed the receiver): its held
    deliveries go out on the worker's next poll instead of waiting for a probe."""
    e = get_endpoint(s, endpoint_id, lock=True)
    _close_circuit(e)
    s.flush()
    return e


def disable_endpoint(s: Session, e: WebhookEndpoint, reason: str) -> int:
    """Stop sending to an endpoint. Its queued deliveries become dead (they can be
    redelivered once it is enabled again). Returns how many were cancelled."""
    e.enabled = False
    e.disabled_reason = reason
    result = s.execute(
        update(WebhookDelivery)
        .where(
            WebhookDelivery.endpoint_id == e.id,
            WebhookDelivery.status == DeliveryStatus.PENDING,
        )
        .values(status=DeliveryStatus.DEAD, last_error=f"endpoint disabled: {reason}")
        .execution_options(synchronize_session=False)
    )
    return int(getattr(result, "rowcount", 0) or 0)


def rotate_secret(s: Session, endpoint_id: uuid.UUID, *, grace: dt.timedelta) -> WebhookEndpoint:
    """Issue a new secret. The old one keeps signing (as a second ``v1``) for ``grace``."""
    e = get_endpoint(s, endpoint_id, lock=True)
    if grace > dt.timedelta(0):
        e.previous_secret = e.secret
        e.previous_secret_expires_at = dt.datetime.now(dt.UTC) + grace
    else:
        e.previous_secret = None
        e.previous_secret_expires_at = None
    e.secret = generate_secret()
    s.flush()
    return e


def active_secrets(e: WebhookEndpoint, now: dt.datetime | None = None) -> list[str]:
    current = now or dt.datetime.now(dt.UTC)
    out = [e.secret]
    if (
        e.previous_secret
        and e.previous_secret_expires_at is not None
        and e.previous_secret_expires_at > current
    ):
        out.append(e.previous_secret)
    return out


# --------------------------------------------------------------------------- outbox


def _max_attempts(s: Session) -> int:
    settings = s.info.get("settings")
    return settings.webhook_max_attempts if settings is not None else DEFAULT_MAX_ATTEMPTS


def emit(
    s: Session,
    type: str,
    data: dict[str, Any],
    *,
    max_attempts: int | None = None,
    only_endpoint: uuid.UUID | None = None,
) -> WebhookEvent:
    """Record an event and fan it out to subscribed endpoints, in the caller's transaction."""
    attempts = max_attempts or _max_attempts(s)
    event = WebhookEvent(id=uuid.uuid4(), type=type, payload=data)
    s.add(event)
    q = select(WebhookEndpoint).where(WebhookEndpoint.enabled.is_(True))
    if only_endpoint is not None:
        q = q.where(WebhookEndpoint.id == only_endpoint)
    targets = [e for e in s.scalars(q) if only_endpoint is not None or e.subscribes_to(type)]
    s.flush()
    for endpoint in targets:
        s.add(
            WebhookDelivery(
                id=uuid.uuid4(),
                event_id=event.id,
                endpoint_id=endpoint.id,
                status=DeliveryStatus.PENDING,
                attempts=0,
                max_attempts=attempts,
                next_attempt_at=func.now(),
            )
        )
    s.flush()
    metrics.count(s, metrics.EVENTS, type=type)
    return event


def ping(s: Session, endpoint_id: uuid.UUID) -> WebhookDelivery:
    """Queue a ``ping`` event for one endpoint, to test its URL and signature check."""
    e = get_endpoint(s, endpoint_id)
    if not e.enabled:
        raise Conflict("webhook endpoint is disabled; enable it first")
    event = emit(
        s,
        EventType.PING.value,
        {"endpoint_id": str(e.id)},
        only_endpoint=e.id,
    )
    delivery = s.scalar(select(WebhookDelivery).where(WebhookDelivery.event_id == event.id))
    assert delivery is not None
    return delivery


def list_events(
    s: Session, *, limit: int, after_seq: int | None = None, type: str | None = None
) -> list[WebhookEvent]:
    q = select(WebhookEvent).order_by(WebhookEvent.seq).limit(limit)
    if after_seq is not None:
        q = q.where(WebhookEvent.seq > after_seq)
    if type is not None:
        q = q.where(WebhookEvent.type == type)
    return list(s.scalars(q))


def get_event(s: Session, event_id: uuid.UUID) -> WebhookEvent:
    event = s.get(WebhookEvent, event_id)
    if event is None:
        raise NotFound(f"event {event_id} not found")
    return event


# --------------------------------------------------------------------------- deliveries


def list_deliveries(
    s: Session,
    endpoint_id: uuid.UUID,
    *,
    limit: int,
    after_seq: int | None = None,
    status: DeliveryStatus | None = None,
) -> list[WebhookDelivery]:
    get_endpoint(s, endpoint_id)
    q = (
        select(WebhookDelivery)
        .join(WebhookEvent, WebhookEvent.id == WebhookDelivery.event_id)
        .where(WebhookDelivery.endpoint_id == endpoint_id)
        .order_by(WebhookEvent.seq)
        .limit(limit)
    )
    if after_seq is not None:
        q = q.where(WebhookEvent.seq > after_seq)
    if status is not None:
        q = q.where(WebhookDelivery.status == status)
    return list(s.scalars(q).unique())


def get_delivery(s: Session, delivery_id: uuid.UUID) -> WebhookDelivery:
    d = s.get(WebhookDelivery, delivery_id)
    if d is None:
        raise NotFound(f"webhook delivery {delivery_id} not found")
    return d


def redeliver(
    s: Session, delivery_id: uuid.UUID, *, extra_attempts: int | None = None
) -> WebhookDelivery:
    """Queue a delivery again now, with a fresh attempt budget (e.g. after an outage)."""
    d = s.scalar(
        select(WebhookDelivery)
        .where(WebhookDelivery.id == delivery_id)
        .with_for_update(of=WebhookDelivery)
        .execution_options(populate_existing=True)
    )
    if d is None:
        raise NotFound(f"webhook delivery {delivery_id} not found")
    if not d.endpoint.enabled:
        raise Conflict("webhook endpoint is disabled; enable it before redelivering")
    d.status = DeliveryStatus.PENDING
    d.max_attempts = d.attempts + (extra_attempts or _max_attempts(s))
    d.next_attempt_at = func.now()
    d.delivered_at = None
    s.flush()
    s.refresh(d)
    return d
