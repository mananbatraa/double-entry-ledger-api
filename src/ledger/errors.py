"""Domain errors. The API layer maps each to an RFC 9457 problem+json response."""

from __future__ import annotations

from typing import Any


class LedgerError(Exception):
    """Base class for errors a client can act on."""

    status_code = 400
    code = "ledger_error"
    title = "Ledger error"

    def __init__(self, detail: str, **extra: Any) -> None:
        super().__init__(detail)
        self.detail = detail
        self.extra = extra


class NotFound(LedgerError):
    status_code = 404
    code = "not_found"
    title = "Resource not found"


class ValidationFailed(LedgerError):
    status_code = 422
    code = "validation_failed"
    title = "Request failed validation"


class UnbalancedEntry(ValidationFailed):
    code = "unbalanced_entry"
    title = "Journal entry does not balance"


class CurrencyMismatch(ValidationFailed):
    code = "currency_mismatch"
    title = "Posting currency does not match account currency"


class InsufficientFunds(LedgerError):
    status_code = 422
    code = "insufficient_funds"
    title = "Account balance would go negative"


class Conflict(LedgerError):
    status_code = 409
    code = "conflict"
    title = "Conflict"


class AlreadyReversed(Conflict):
    code = "already_reversed"
    title = "Journal entry was already reversed"


class HoldNotPending(Conflict):
    code = "hold_not_pending"
    title = "Hold was already captured or voided"


class HoldExpired(Conflict):
    code = "hold_expired"
    title = "Hold has expired"


class IdempotencyKeyReused(LedgerError):
    status_code = 422
    code = "idempotency_key_reused"
    title = "Idempotency key was used with a different request"


class IdempotencyKeyMissing(LedgerError):
    status_code = 400
    code = "idempotency_key_missing"
    title = "Idempotency-Key header is required"


class Unauthenticated(LedgerError):
    """No usable credentials: missing, malformed, unknown, revoked or expired API key."""

    status_code = 401
    code = "unauthenticated"
    title = "Authentication required"
    headers = {"WWW-Authenticate": 'Bearer realm="ledger"'}  # noqa: RUF012


class InsufficientScope(LedgerError):
    status_code = 403
    code = "insufficient_scope"
    title = "API key lacks the scope this request needs"
