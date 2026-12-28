"""API keys: scoped bearer credentials for every /v1 route.

A key looks like ``ldgr_3f9c0a1b2c4d_<43 url-safe chars>``:

* ``ldgr_`` is a fixed prefix, so secret scanners (and people) recognise a leaked key;
* the 12 hex characters are the key's public id, used to find its row (an index lookup,
  never a comparison against every stored secret);
* the rest is 256 bits from :mod:`secrets`.

Only SHA-256 of the secret is stored. A slow password hash (bcrypt, argon2) protects
low-entropy human passwords from offline guessing; a 256-bit random secret cannot be
guessed, so a fast digest is the standard choice and keeps authentication to one indexed
SELECT. The digest comparison is constant-time, and an unknown public id still pays for a
comparison, so response timing does not reveal which ids exist.

Scopes are least-privilege grants per resource family (``ledger:read``,
``ledger:write``, ...). A key can only mint keys whose scopes it holds itself.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import re
import secrets
import uuid
from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ledger import metrics
from ledger.errors import InsufficientScope, NotFound, Unauthenticated, ValidationFailed
from ledger.models import ApiKey

PREFIX = "ldgr_"
_KEY_RE = re.compile(r"^ldgr_([0-9a-f]{12})_([A-Za-z0-9_-]{43})$")
_DUMMY_DIGEST = hashlib.sha256(b"no such key").digest()

#: Every scope a route can require, with what it grants.
SCOPES: dict[str, str] = {
    "ledger:read": "Read accounts, balances, postings, entries, reports and the event log.",
    "ledger:write": "Create accounts and post entries, transfers and reversals.",
    "webhooks:read": "Read webhook endpoints and deliveries.",
    "webhooks:write": "Create, change, rotate, ping and reset webhook endpoints; redeliver.",
    "reconciliation:read": "Read reconciliation runs, items and reports.",
    "reconciliation:write": "Upload statements to reconcile.",
    "api_keys:manage": "Create, list and revoke API keys (only with scopes the caller holds).",
}


@dataclass(frozen=True, slots=True)
class Principal:
    """Who is calling. ``owner`` namespaces the caller's idempotency keys."""

    key_id: uuid.UUID | None
    name: str
    scopes: frozenset[str]

    @property
    def owner(self) -> str:
        return "" if self.key_id is None else str(self.key_id)

    def require(self, scope: str) -> None:
        if scope not in self.scopes:
            metrics.AUTH_FAILURES.labels("insufficient_scope").inc()
            raise InsufficientScope(
                f"this API key does not have the {scope!r} scope", required_scope=scope
            )


#: The caller when authentication is turned off (``LEDGER_AUTH_ENABLED=false``).
ANONYMOUS = Principal(key_id=None, name="anonymous", scopes=frozenset(SCOPES))


def digest(secret: str) -> bytes:
    return hashlib.sha256(secret.encode()).digest()


def validate_scopes(scopes: Iterable[str]) -> list[str]:
    """Deduplicated, sorted scopes; unknown or empty sets are rejected."""
    wanted = sorted(set(scopes))
    if not wanted:
        raise ValidationFailed("an API key needs at least one scope")
    unknown = [x for x in wanted if x not in SCOPES]
    if unknown:
        raise ValidationFailed(
            f"unknown scope(s): {', '.join(unknown)}", allowed_scopes=sorted(SCOPES)
        )
    return wanted


def create_key(
    s: Session,
    *,
    name: str,
    scopes: Iterable[str],
    expires_at: dt.datetime | None = None,
    granted_by: Principal | None = None,
) -> tuple[ApiKey, str]:
    """Store a new key and return it with its plaintext, which is never stored."""
    wanted = validate_scopes(scopes)
    if granted_by is not None:
        excess = [x for x in wanted if x not in granted_by.scopes]
        if excess:
            raise InsufficientScope(
                f"cannot grant scope(s) the calling key does not hold: {', '.join(excess)}",
                required_scope=excess[0],
            )
    if expires_at is not None and expires_at <= dt.datetime.now(dt.UTC):
        raise ValidationFailed("expires_at must be in the future")
    public_id = secrets.token_hex(6)
    secret = secrets.token_urlsafe(32)
    key = ApiKey(
        public_id=public_id,
        secret_sha256=digest(secret),
        name=name,
        scopes=wanted,
        expires_at=expires_at,
    )
    s.add(key)
    s.flush()
    return key, f"{PREFIX}{public_id}_{secret}"


def list_keys(s: Session) -> list[ApiKey]:
    return list(s.scalars(select(ApiKey).order_by(ApiKey.created_at, ApiKey.id)))


def get_key(s: Session, key_id: uuid.UUID) -> ApiKey:
    key = s.get(ApiKey, key_id)
    if key is None:
        raise NotFound(f"API key {key_id} not found")
    return key


def find_key(s: Session, ref: str) -> ApiKey:
    """Find a key by id or public id (what ``ledger api-keys list`` shows)."""
    try:
        return get_key(s, uuid.UUID(ref))
    except ValueError:
        key = s.scalar(select(ApiKey).where(ApiKey.public_id == ref))
        if key is None:
            raise NotFound(f"API key {ref!r} not found") from None
        return key


def revoke_key(s: Session, key: ApiKey) -> ApiKey:
    """Revoke at once and for good; revoking twice keeps the first time."""
    if key.revoked_at is None:
        key.revoked_at = dt.datetime.now(dt.UTC)
    s.flush()
    return key


def _reject(reason: str, detail: str) -> Unauthenticated:
    metrics.AUTH_FAILURES.labels(reason).inc()
    return Unauthenticated(detail)


def authenticate(
    s: Session,
    token: str | None,
    *,
    touch_interval: dt.timedelta = dt.timedelta(seconds=60),
    now: dt.datetime | None = None,
) -> Principal:
    """Resolve a bearer token to a :class:`Principal` or raise ``Unauthenticated``.

    The 401 detail never says whether a key exists; the reason is only in the
    ``ledger_auth_failures_total`` metric.
    """
    if not token:
        raise _reject("missing", "send an API key as 'Authorization: Bearer <key>'")
    m = _KEY_RE.match(token)
    if m is None:
        raise _reject("malformed", "the API key is not valid")
    public_id, secret = m.groups()
    key = s.scalar(select(ApiKey).where(ApiKey.public_id == public_id))
    stored = key.secret_sha256 if key is not None else _DUMMY_DIGEST
    if not hmac.compare_digest(stored, digest(secret)) or key is None:
        raise _reject("unknown", "the API key is not valid")
    now = now or dt.datetime.now(dt.UTC)
    if key.revoked_at is not None:
        raise _reject("revoked", "the API key is not valid")
    if key.expires_at is not None and key.expires_at <= now:
        raise _reject("expired", "the API key is not valid")
    if key.last_used_at is None or now - key.last_used_at >= touch_interval:
        # Conditional so concurrent requests on one key write it once per interval.
        s.execute(
            update(ApiKey)
            .where(
                ApiKey.id == key.id,
                (ApiKey.last_used_at.is_(None)) | (ApiKey.last_used_at <= now - touch_interval),
            )
            .values(last_used_at=now)
        )
    return Principal(key_id=key.id, name=key.name, scopes=frozenset(key.scopes))
