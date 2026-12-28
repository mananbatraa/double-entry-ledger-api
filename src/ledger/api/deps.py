"""Shared request plumbing: database access, authentication and scopes, pagination
cursors, idempotent execution."""

from __future__ import annotations

import base64
import binascii
import datetime as dt
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Request, Security
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

from ledger import auth, idempotency
from ledger.auth import Principal
from ledger.config import Settings
from ledger.db import Database
from ledger.errors import IdempotencyKeyMissing, ValidationFailed
from ledger.idempotency import Operation


def get_db(request: Request) -> Database:
    db: Database = request.app.state.db
    return db


DB = Annotated[Database, Depends(get_db)]

_bearer = HTTPBearer(
    auto_error=False,
    scheme_name="ApiKey",
    description="An API key from `ledger api-keys create` or `POST /v1/api-keys`.",
)


def current_principal(
    request: Request,
    db: DB,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Security(_bearer)],
) -> Principal:
    """The caller behind ``Authorization: Bearer <key>``. FastAPI caches it per request,
    so a route that both requires a scope and needs the principal authenticates once."""
    settings: Settings = request.app.state.settings
    if not settings.auth_enabled:
        return auth.ANONYMOUS
    token = credentials.credentials if credentials is not None else None
    interval = dt.timedelta(seconds=settings.api_key_touch_interval_seconds)
    return db.transact(lambda s: auth.authenticate(s, token, touch_interval=interval))


CurrentPrincipal = Annotated[Principal, Depends(current_principal)]


def required_scope(route: APIRoute) -> str | None:
    """The scope a route was declared with through :func:`requires`, if any."""
    for dep in route.dependant.dependencies:
        scope: str | None = getattr(dep.call, "required_scope", None)
        if scope is not None:
            return scope
    return None


def document_scopes(router: APIRouter) -> None:
    """Show each route's required scope in the OpenAPI document (idempotent)."""
    for route in router.routes:
        if isinstance(route, APIRoute) and (scope := required_scope(route)):
            note = f"Requires an API key with the `{scope}` scope."
            if note not in route.description:
                route.description = f"{route.description}\n\n{note}".strip()
            route.openapi_extra = {**(route.openapi_extra or {}), "x-required-scope": scope}


def requires(scope: str) -> Any:
    """Route dependency: the caller's key must hold ``scope`` (401 without a valid key,
    403 with a key that lacks it). ``tests/test_auth.py`` checks every /v1 route has one."""
    if scope not in auth.SCOPES:
        raise ValueError(f"unknown scope {scope!r}")

    def check(principal: CurrentPrincipal) -> Principal:
        principal.require(scope)
        return principal

    check.required_scope = scope  # type: ignore[attr-defined]
    return Depends(check)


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
    principal: Principal,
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
        owner=principal.owner,
    )
    headers = {"Idempotent-Replayed": "true"} if result.replayed else None
    return JSONResponse(result.body, status_code=result.status, headers=headers)
