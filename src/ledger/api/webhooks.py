"""Webhook management routes: endpoints, the event log, deliveries and redelivery.

Endpoint creation is deliberately not idempotency-keyed: the response carries the signing
secret, and replaying it would mean storing secrets in the idempotency table.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Annotated

from fastapi import APIRouter, Query, Request
from sqlalchemy.orm import Session

from ledger.api.deps import DB, decode_cursor, encode_cursor, requires
from ledger.api.routes import ERRORS, Limit, _limit
from ledger.api.schemas import (
    EventOut,
    Page,
    RedeliverRequest,
    WebhookDeliveryOut,
    WebhookEndpointCreate,
    WebhookEndpointOut,
    WebhookEndpointUpdate,
    WebhookEndpointWithSecret,
)
from ledger.config import Settings
from ledger.domain import DeliveryStatus
from ledger.webhooks import service as wh

router = APIRouter(prefix="/v1", responses=ERRORS, tags=["webhooks"])


def _settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


@router.post(
    "/webhook-endpoints",
    status_code=201,
    response_model=WebhookEndpointWithSecret,
    dependencies=[requires("webhooks:write")],
)
def create_endpoint(
    request: Request, body: WebhookEndpointCreate, db: DB
) -> WebhookEndpointWithSecret:
    allow_http = _settings(request).webhook_allow_http

    def tx(s: Session) -> WebhookEndpointWithSecret:
        e = wh.create_endpoint(
            s,
            url=body.url,
            allow_http=allow_http,
            description=body.description,
            event_types=body.event_types,
        )
        return WebhookEndpointWithSecret.of(e)

    return db.transact(tx)


@router.get(
    "/webhook-endpoints",
    response_model=list[WebhookEndpointOut],
    dependencies=[requires("webhooks:read")],
)
def list_endpoints(db: DB) -> list[WebhookEndpointOut]:
    with db.session() as s:
        return [WebhookEndpointOut.of(e) for e in wh.list_endpoints(s)]


@router.get(
    "/webhook-endpoints/{endpoint_id}",
    response_model=WebhookEndpointOut,
    dependencies=[requires("webhooks:read")],
)
def get_endpoint(endpoint_id: uuid.UUID, db: DB) -> WebhookEndpointOut:
    with db.session() as s:
        return WebhookEndpointOut.of(wh.get_endpoint(s, endpoint_id))


@router.patch(
    "/webhook-endpoints/{endpoint_id}",
    response_model=WebhookEndpointOut,
    dependencies=[requires("webhooks:write")],
)
def update_endpoint(
    request: Request, endpoint_id: uuid.UUID, body: WebhookEndpointUpdate, db: DB
) -> WebhookEndpointOut:
    allow_http = _settings(request).webhook_allow_http

    def tx(s: Session) -> WebhookEndpointOut:
        e = wh.update_endpoint(
            s,
            endpoint_id,
            allow_http=allow_http,
            url=body.url,
            description=body.description,
            event_types=body.event_types,
            enabled=body.enabled,
        )
        return WebhookEndpointOut.of(e)

    return db.transact(tx)


@router.post(
    "/webhook-endpoints/{endpoint_id}/rotate-secret",
    response_model=WebhookEndpointWithSecret,
    dependencies=[requires("webhooks:write")],
)
def rotate_secret(request: Request, endpoint_id: uuid.UUID, db: DB) -> WebhookEndpointWithSecret:
    grace = dt.timedelta(hours=_settings(request).webhook_secret_grace_hours)
    return db.transact(
        lambda s: WebhookEndpointWithSecret.of(wh.rotate_secret(s, endpoint_id, grace=grace))
    )


@router.post(
    "/webhook-endpoints/{endpoint_id}/reset-circuit",
    response_model=WebhookEndpointOut,
    dependencies=[requires("webhooks:write")],
)
def reset_circuit(endpoint_id: uuid.UUID, db: DB) -> WebhookEndpointOut:
    """Close a tripped circuit breaker so held deliveries are sent on the next poll."""
    return db.transact(lambda s: WebhookEndpointOut.of(wh.reset_circuit(s, endpoint_id)))


@router.post(
    "/webhook-endpoints/{endpoint_id}/ping",
    status_code=202,
    response_model=WebhookDeliveryOut,
    dependencies=[requires("webhooks:write")],
)
def ping_endpoint(endpoint_id: uuid.UUID, db: DB) -> WebhookDeliveryOut:
    """Queue a signed ``ping`` event for this endpoint only."""
    return db.transact(lambda s: WebhookDeliveryOut.of(wh.ping(s, endpoint_id)))


@router.get(
    "/webhook-endpoints/{endpoint_id}/deliveries",
    response_model=Page[WebhookDeliveryOut],
    dependencies=[requires("webhooks:read")],
)
def list_deliveries(
    request: Request,
    endpoint_id: uuid.UUID,
    db: DB,
    limit: Limit = 50,
    cursor: str | None = None,
    status: DeliveryStatus | None = None,
) -> Page[WebhookDeliveryOut]:
    n = _limit(request, limit)
    with db.session() as s:
        rows = wh.list_deliveries(
            s, endpoint_id, limit=n + 1, after_seq=decode_cursor(cursor, int), status=status
        )
        more = len(rows) > n
        rows = rows[:n]
        data = [WebhookDeliveryOut.of(d) for d in rows]
    return Page[WebhookDeliveryOut](
        data=data, next_cursor=encode_cursor(data[-1].event_seq) if more else None
    )


@router.get(
    "/webhook-deliveries/{delivery_id}",
    response_model=WebhookDeliveryOut,
    dependencies=[requires("webhooks:read")],
)
def get_delivery(delivery_id: uuid.UUID, db: DB) -> WebhookDeliveryOut:
    with db.session() as s:
        return WebhookDeliveryOut.of(wh.get_delivery(s, delivery_id), with_attempts=True)


@router.post(
    "/webhook-deliveries/{delivery_id}/redeliver",
    status_code=202,
    response_model=WebhookDeliveryOut,
    dependencies=[requires("webhooks:write")],
)
def redeliver(
    delivery_id: uuid.UUID, db: DB, body: RedeliverRequest | None = None
) -> WebhookDeliveryOut:
    extra = body.max_attempts if body else None
    return db.transact(
        lambda s: WebhookDeliveryOut.of(wh.redeliver(s, delivery_id, extra_attempts=extra))
    )


@router.get(
    "/events",
    response_model=Page[EventOut],
    tags=["events"],
    dependencies=[requires("ledger:read")],
)
def list_events(
    request: Request,
    db: DB,
    limit: Limit = 50,
    cursor: str | None = None,
    type: Annotated[str | None, Query(description="Only events of this type")] = None,
) -> Page[EventOut]:
    """The full event history, in commit order: lets a consumer backfill missed webhooks."""
    n = _limit(request, limit)
    with db.session() as s:
        rows = wh.list_events(s, limit=n + 1, after_seq=decode_cursor(cursor, int), type=type)
        more = len(rows) > n
        rows = rows[:n]
        data = [EventOut.of(e) for e in rows]
    return Page[EventOut](data=data, next_cursor=encode_cursor(rows[-1].seq) if more else None)


@router.get(
    "/events/{event_id}",
    response_model=EventOut,
    tags=["events"],
    dependencies=[requires("ledger:read")],
)
def get_event(event_id: uuid.UUID, db: DB) -> EventOut:
    with db.session() as s:
        return EventOut.of(wh.get_event(s, event_id))
