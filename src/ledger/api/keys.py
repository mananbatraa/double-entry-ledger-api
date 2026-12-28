"""API key management and ``/v1/me``. Keys can also be managed offline with
``ledger api-keys`` (which is how the first key is created)."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Request
from sqlalchemy.orm import Session

from ledger import auth
from ledger.api.deps import DB, CurrentPrincipal, requires
from ledger.api.routes import ERRORS
from ledger.api.schemas import ApiKeyCreate, ApiKeyOut, ApiKeyWithSecret, WhoAmI

router = APIRouter(prefix="/v1", responses=ERRORS, tags=["api keys"])


@router.get("/me", response_model=WhoAmI)
def whoami(request: Request, principal: CurrentPrincipal) -> WhoAmI:
    """The calling key and its scopes (any valid key; no scope needed)."""
    return WhoAmI(
        key_id=principal.key_id,
        name=principal.name,
        scopes=sorted(principal.scopes),
        auth_enabled=request.app.state.settings.auth_enabled,
    )


@router.post(
    "/api-keys",
    status_code=201,
    response_model=ApiKeyWithSecret,
    dependencies=[requires("api_keys:manage")],
)
def create_api_key(body: ApiKeyCreate, db: DB, principal: CurrentPrincipal) -> ApiKeyWithSecret:
    """Create a key with a subset of the caller's scopes. The response is the only time the
    key is shown. Not idempotency-keyed, for the same reason as webhook secrets: replaying
    the response would mean storing the key."""

    def tx(s: Session) -> ApiKeyWithSecret:
        key, plaintext = auth.create_key(
            s, name=body.name, scopes=body.scopes, expires_at=body.expires_at, granted_by=principal
        )
        return ApiKeyWithSecret(**ApiKeyOut.of(key).model_dump(), key=plaintext)

    return db.transact(tx)


@router.get("/api-keys", response_model=list[ApiKeyOut], dependencies=[requires("api_keys:manage")])
def list_api_keys(db: DB) -> list[ApiKeyOut]:
    with db.session() as s:
        return [ApiKeyOut.of(k) for k in auth.list_keys(s)]


@router.get(
    "/api-keys/{key_id}", response_model=ApiKeyOut, dependencies=[requires("api_keys:manage")]
)
def get_api_key(key_id: uuid.UUID, db: DB) -> ApiKeyOut:
    with db.session() as s:
        return ApiKeyOut.of(auth.get_key(s, key_id))


@router.post(
    "/api-keys/{key_id}/revoke",
    response_model=ApiKeyOut,
    dependencies=[requires("api_keys:manage")],
)
def revoke_api_key(key_id: uuid.UUID, db: DB) -> ApiKeyOut:
    """Revoke a key immediately: the next request with it gets 401. Revoking is final;
    rotate by creating the replacement first, then revoking the old key."""
    return db.transact(lambda s: ApiKeyOut.of(auth.revoke_key(s, auth.get_key(s, key_id))))
