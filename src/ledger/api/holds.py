"""HTTP routes for authorization holds: create, capture, void, read."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from ledger.api.deps import (
    DB,
    CurrentPrincipal,
    IdempotencyKey,
    decode_cursor,
    encode_cursor,
    requires,
    run_idempotent,
)
from ledger.api.routes import ERRORS, Limit
from ledger.api.schemas import HoldCapture, HoldCreate, HoldOut, Page
from ledger.config import Settings
from ledger.domain import HoldStatus
from ledger.errors import ValidationFailed
from ledger.services import holds as svc

router = APIRouter(prefix="/v1/holds", tags=["holds"], responses=ERRORS)


@router.post("", status_code=201, response_model=HoldOut, dependencies=[requires("ledger:write")])
def create_hold(
    request: Request,
    body: HoldCreate,
    db: DB,
    principal: CurrentPrincipal,
    key: IdempotencyKey = None,
) -> JSONResponse:
    """Reserve funds on the source account. Its balance stays; `available` drops."""
    settings: Settings = request.app.state.settings
    ttl = body.expires_in_seconds or min(
        settings.hold_default_ttl_seconds, settings.hold_max_ttl_seconds
    )
    if ttl > settings.hold_max_ttl_seconds:
        raise ValidationFailed(f"expires_in_seconds may be at most {settings.hold_max_ttl_seconds}")

    def op(s: Session) -> tuple[int, dict[str, Any]]:
        hold = svc.create_hold(
            s,
            source_id=body.source_account_id,
            destination_id=body.destination_account_id,
            amount=body.amount,
            expires_in=dt.timedelta(seconds=ttl),
            description=body.description,
            external_ref=body.external_ref,
            metadata=body.metadata,
        )
        return 201, HoldOut.of(hold).model_dump(mode="json")

    return run_idempotent(
        db, scope="POST /v1/holds", key=key, body=body, operation=op, principal=principal
    )


@router.get("", response_model=Page[HoldOut], dependencies=[requires("ledger:read")])
def list_holds(
    request: Request,
    db: DB,
    limit: Limit = 50,
    cursor: str | None = None,
    account_id: uuid.UUID | None = None,
    status: HoldStatus | None = None,
    external_ref: str | None = None,
) -> Page[HoldOut]:
    """Holds in creation order. `account_id` is the source (the account being reserved)."""
    n = min(limit, request.app.state.settings.max_page_size)
    with db.session() as s:
        rows = svc.list_holds(
            s,
            limit=n + 1,
            after_seq=decode_cursor(cursor, int),
            account_id=account_id,
            status=status,
            external_ref=external_ref,
        )
    more = len(rows) > n
    rows = rows[:n]
    return Page[HoldOut](
        data=[HoldOut.of(h) for h in rows],
        next_cursor=encode_cursor(rows[-1].seq) if more else None,
    )


@router.get("/{hold_id}", response_model=HoldOut, dependencies=[requires("ledger:read")])
def get_hold(hold_id: uuid.UUID, db: DB) -> HoldOut:
    with db.session() as s:
        return HoldOut.of(svc.get_hold(s, hold_id))


@router.post("/{hold_id}/capture", response_model=HoldOut, dependencies=[requires("ledger:write")])
def capture_hold(
    hold_id: uuid.UUID,
    db: DB,
    principal: CurrentPrincipal,
    body: HoldCapture | None = None,
    key: IdempotencyKey = None,
) -> JSONResponse:
    """Post the transfer for all or part of the hold; the rest is released."""
    req = body or HoldCapture.model_validate({})

    def op(s: Session) -> tuple[int, dict[str, Any]]:
        hold = svc.capture_hold(
            s,
            hold_id,
            amount=req.amount,
            description=req.description,
            effective_date=req.effective_date,
            metadata=req.metadata,
        )
        return 200, HoldOut.of(hold).model_dump(mode="json")

    return run_idempotent(
        db,
        scope=f"POST /v1/holds/{hold_id}/capture",
        key=key,
        body=req,
        operation=op,
        principal=principal,
    )


@router.post("/{hold_id}/void", response_model=HoldOut, dependencies=[requires("ledger:write")])
def void_hold(
    hold_id: uuid.UUID, db: DB, principal: CurrentPrincipal, key: IdempotencyKey = None
) -> JSONResponse:
    """Release the hold without moving money."""

    def op(s: Session) -> tuple[int, dict[str, Any]]:
        return 200, HoldOut.of(svc.void_hold(s, hold_id)).model_dump(mode="json")

    return run_idempotent(
        db,
        scope=f"POST /v1/holds/{hold_id}/void",
        key=key,
        body=None,
        operation=op,
        principal=principal,
    )
