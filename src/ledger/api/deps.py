"""Shared request plumbing: database access, pagination cursors, idempotent execution."""

from __future__ import annotations

import base64
import binascii
from typing import Annotated, Any

from fastapi import Depends, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ledger import idempotency
from ledger.db import Database
from ledger.errors import IdempotencyKeyMissing, ValidationFailed
from ledger.idempotency import Operation


def get_db(request: Request) -> Database:
    db: Database = request.app.state.db
    return db


DB = Annotated[Database, Depends(get_db)]
IdempotencyKey = Annotated[
    str | None,
    Header(
        alias="Idempotency-Key",
        description="Client-chosen unique key; retries with the same key run at most once.",
    ),
]


def encode_cursor(value: int | str) -> str:
    raw = f"{type(value).__name__}:{value}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str | None, kind: type[int] | type[str]) -> Any:
    if cursor is None:
        return None
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        tag, _, value = raw.partition(":")
        if tag != kind.__name__:
            raise ValueError(tag)
        return kind(value)
    except (ValueError, binascii.Error, UnicodeDecodeError) as exc:
        raise ValidationFailed("invalid pagination cursor") from exc


def run_idempotent(
    db: Database,
    *,
    scope: str,
    key: str | None,
    body: BaseModel | None,
    operation: Operation,
    require_key: bool = True,
) -> JSONResponse:
    if key is None and require_key:
        raise IdempotencyKeyMissing(f"{scope} requires an Idempotency-Key header")
    payload = body.model_dump(mode="json") if body is not None else None
    result = idempotency.execute(
        db,
        scope=scope,
        key=key,
        request_hash=idempotency.fingerprint(scope, payload),
        operation=operation,
    )
    headers = {"Idempotent-Replayed": "true"} if result.replayed else None
    return JSONResponse(result.body, status_code=result.status, headers=headers)
