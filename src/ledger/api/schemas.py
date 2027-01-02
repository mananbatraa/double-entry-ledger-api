"""Request and response bodies of the HTTP API."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from ledger.domain import (
    MAX_AMOUNT,
    AccountType,
    DeliveryStatus,
    Direction,
    HoldStatus,
    MatchMethod,
    ReconciliationItemKind,
    ReconciliationStatus,
)
from ledger.models import (
    Account,
    ApiKey,
    Hold,
    JournalEntry,
    Posting,
    ReconciliationItem,
    ReconciliationRun,
    WebhookAttempt,
    WebhookDelivery,
    WebhookEndpoint,
    WebhookEvent,
)
from ledger.services.ledger import BalanceAsOf, TrialBalanceLine

Currency = Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]
Amount = Annotated[int, Field(gt=0, le=MAX_AMOUNT, description="Minor units, e.g. cents")]
Code = Annotated[
    str, StringConstraints(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9_.:\-/]+$")
]
Metadata = Annotated[dict[str, Any], Field(default_factory=dict)]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --------------------------------------------------------------------------- requests


class AccountCreate(_In):
    code: Code = Field(description="Unique human-readable key, e.g. customer:42:wallet")
    name: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    type: AccountType
    currency: Currency
    allow_negative: bool = Field(
        default=False, description="If false, postings that overdraw the account are rejected"
    )
    metadata: Metadata


class PostingIn(_In):
    account_id: uuid.UUID
    direction: Direction
    amount: Amount
    currency: Currency


class EntryCreate(_In):
    postings: list[PostingIn] = Field(min_length=2, max_length=500)
    description: Annotated[str, StringConstraints(max_length=1000)] = ""
    external_ref: Annotated[str, StringConstraints(max_length=200)] | None = None
    effective_date: dt.date | None = None
    metadata: Metadata


class TransferCreate(_In):
    source_account_id: uuid.UUID
    destination_account_id: uuid.UUID
    amount: Amount
    description: Annotated[str, StringConstraints(max_length=1000)] = ""
    external_ref: Annotated[str, StringConstraints(max_length=200)] | None = None
    effective_date: dt.date | None = None
    metadata: Metadata


class ReversalCreate(_In):
    description: Annotated[str, StringConstraints(max_length=1000)] | None = None
    effective_date: dt.date | None = Field(
        default=None,
        description="Not before the original entry's date. Default: today, or the original's "
        "date if that is in the future",
    )
    metadata: Metadata


class HoldCreate(_In):
    source_account_id: uuid.UUID = Field(description="Account whose funds are reserved")
    destination_account_id: uuid.UUID = Field(description="Account a capture pays into")
    amount: Amount
    expires_in_seconds: int | None = Field(
        default=None, ge=1, description="Lifetime of the hold (server default if unset)"
    )
    description: Annotated[str, StringConstraints(max_length=1000)] = ""
    external_ref: Annotated[str, StringConstraints(max_length=200)] | None = None
    metadata: Metadata


class HoldCapture(_In):
    amount: Amount | None = Field(
        default=None, description="At most the held amount (default: all); the rest is released"
    )
    description: Annotated[str, StringConstraints(max_length=1000)] | None = None
    effective_date: dt.date | None = None
    metadata: Metadata


EventTypeName = Annotated[str, StringConstraints(min_length=1, max_length=100)]
Url = Annotated[str, StringConstraints(min_length=8, max_length=2000)]


class WebhookEndpointCreate(_In):
    url: Url = Field(description="https URL that receives POSTed events")
    description: Annotated[str, StringConstraints(max_length=500)] = ""
    event_types: list[EventTypeName] = Field(
        default_factory=list, max_length=20, description="Empty list subscribes to every type"
    )


class WebhookEndpointUpdate(_In):
    url: Url | None = None
    description: Annotated[str, StringConstraints(max_length=500)] | None = None
    event_types: list[EventTypeName] | None = Field(default=None, max_length=20)
    enabled: bool | None = None


class RedeliverRequest(_In):
    max_attempts: int | None = Field(
        default=None, ge=1, le=50, description="Fresh attempt budget (server default if unset)"
    )


# --------------------------------------------------------------------------- responses


class AccountOut(BaseModel):
    id: uuid.UUID
    code: str
    name: str
    type: AccountType
    normal_balance: Direction
    currency: str
    allow_negative: bool
    balance: int
    debit_total: int
    credit_total: int
    held: int = Field(description="Reserved by pending holds; still part of balance")
    available: int = Field(description="balance - held: what can still be spent")
    version: int
    metadata: dict[str, Any]
    created_at: dt.datetime

    @classmethod
    def of(cls, a: Account) -> AccountOut:
        return cls(
            id=a.id,
            code=a.code,
            name=a.name,
            type=a.type,
            normal_balance=a.normal_balance,
            currency=a.currency,
            allow_negative=a.allow_negative,
            balance=a.balance,
            debit_total=a.debit_total,
            credit_total=a.credit_total,
            held=a.held_total,
            available=a.available,
            version=a.version,
            metadata=a.metadata_,
            created_at=a.created_at,
        )


class PostingOut(BaseModel):
    id: uuid.UUID
    seq: int
    entry_id: uuid.UUID
    account_id: uuid.UUID
    direction: Direction
    amount: int
    currency: str
    created_at: dt.datetime

    @classmethod
    def of(cls, p: Posting) -> PostingOut:
        return cls(
            id=p.id,
            seq=p.seq,
            entry_id=p.entry_id,
            account_id=p.account_id,
            direction=p.direction,
            amount=p.amount,
            currency=p.currency,
            created_at=p.created_at,
        )


class EntryOut(BaseModel):
    id: uuid.UUID
    seq: int
    description: str
    external_ref: str | None
    effective_date: dt.date
    reverses_entry_id: uuid.UUID | None
    metadata: dict[str, Any]
    created_at: dt.datetime
    postings: list[PostingOut]

    @classmethod
    def of(cls, e: JournalEntry) -> EntryOut:
        return cls(
            id=e.id,
            seq=e.seq,
            description=e.description,
            external_ref=e.external_ref,
            effective_date=e.effective_date,
            reverses_entry_id=e.reverses_entry_id,
            metadata=e.metadata_,
            created_at=e.created_at,
            postings=[PostingOut.of(p) for p in e.postings],
        )


class HoldOut(BaseModel):
    id: uuid.UUID
    seq: int
    source_account_id: uuid.UUID
    destination_account_id: uuid.UUID
    amount: int
    currency: str
    status: HoldStatus
    captured_amount: int | None
    entry_id: uuid.UUID | None = Field(description="Journal entry posted by the capture")
    description: str
    external_ref: str | None
    metadata: dict[str, Any]
    expires_at: dt.datetime
    resolved_at: dt.datetime | None
    created_at: dt.datetime

    @classmethod
    def of(cls, h: Hold) -> HoldOut:
        return cls(
            id=h.id,
            seq=h.seq,
            source_account_id=h.source_account_id,
            destination_account_id=h.destination_account_id,
            amount=h.amount,
            currency=h.currency,
            status=h.status,
            captured_amount=h.captured_amount,
            entry_id=h.entry_id,
            description=h.description,
            external_ref=h.external_ref,
            metadata=h.metadata_,
            expires_at=h.expires_at,
            resolved_at=h.resolved_at,
            created_at=h.created_at,
        )


class Page[T](BaseModel):
    data: list[T]
    next_cursor: str | None = Field(
        description="Pass as ?cursor= to get the next page; null on the last page"
    )


class BalanceOut(BaseModel):
    account_id: uuid.UUID
    currency: str
    as_of: dt.date | None
    balance: int
    debit_total: int
    credit_total: int
    held: int | None = Field(description="Reserved by pending holds; null for past dates")
    available: int | None = Field(description="balance - held; null for past dates")

    @classmethod
    def current(cls, a: Account) -> BalanceOut:
        return cls(
            account_id=a.id,
            currency=a.currency,
            as_of=None,
            balance=a.balance,
            debit_total=a.debit_total,
            credit_total=a.credit_total,
            held=a.held_total,
            available=a.available,
        )

    @classmethod
    def historical(cls, b: BalanceAsOf) -> BalanceOut:
        return cls(
            account_id=b.account.id,
            currency=b.account.currency,
            as_of=b.as_of,
            balance=b.balance,
            debit_total=b.debit_total,
            credit_total=b.credit_total,
            held=None,
            available=None,
        )


class TrialBalanceLineOut(BaseModel):
    currency: str
    debit_total: int
    credit_total: int
    balanced: bool

    @classmethod
    def of(cls, line: TrialBalanceLine) -> TrialBalanceLineOut:
        return cls(
            currency=line.currency,
            debit_total=line.debit_total,
            credit_total=line.credit_total,
            balanced=line.balanced,
        )


class TrialBalanceOut(BaseModel):
    balanced: bool
    currencies: list[TrialBalanceLineOut]


class IntegrityOut(BaseModel):
    ok: bool
    accounts_checked: int
    drifted_accounts: list[dict[str, Any]]
    unbalanced_entries: list[str]
    drifted_holds: list[dict[str, Any]]


class CircuitOut(BaseModel):
    """Circuit breaker state. ``open``: deliveries are held until ``open_until``.
    ``half_open``: the cooldown passed and one probe decides. ``closed``: normal."""

    state: Literal["closed", "open", "half_open"]
    consecutive_failures: int
    open_until: dt.datetime | None

    @classmethod
    def of(cls, e: WebhookEndpoint, now: dt.datetime | None = None) -> CircuitOut:
        until = e.circuit_open_until
        if until is None:
            state: Literal["closed", "open", "half_open"] = "closed"
        elif until > (now or dt.datetime.now(dt.UTC)):
            state = "open"
        else:
            state = "half_open"
        return cls(state=state, consecutive_failures=e.consecutive_failures, open_until=until)


class WebhookEndpointOut(BaseModel):
    id: uuid.UUID
    url: str
    description: str
    event_types: list[str]
    enabled: bool
    disabled_reason: str | None
    previous_secret_expires_at: dt.datetime | None
    circuit: CircuitOut
    created_at: dt.datetime

    @classmethod
    def of(cls, e: WebhookEndpoint) -> WebhookEndpointOut:
        return cls(
            id=e.id,
            url=e.url,
            description=e.description,
            event_types=list(e.event_types),
            enabled=e.enabled,
            disabled_reason=e.disabled_reason,
            previous_secret_expires_at=e.previous_secret_expires_at,
            circuit=CircuitOut.of(e),
            created_at=e.created_at,
        )


class WebhookEndpointWithSecret(WebhookEndpointOut):
    """Returned only on create and rotate: the signing secret is not readable later."""

    secret: str

    @classmethod
    def of(cls, e: WebhookEndpoint) -> WebhookEndpointWithSecret:
        return cls(**WebhookEndpointOut.of(e).model_dump(), secret=e.secret)


class EventOut(BaseModel):
    id: uuid.UUID
    seq: int
    type: str
    created_at: dt.datetime
    data: dict[str, Any]

    @classmethod
    def of(cls, e: WebhookEvent) -> EventOut:
        return cls(id=e.id, seq=e.seq, type=e.type, created_at=e.created_at, data=e.payload)


class WebhookAttemptOut(BaseModel):
    attempt: int
    status_code: int | None
    error: str | None
    response_body: str | None
    duration_ms: int
    created_at: dt.datetime

    @classmethod
    def of(cls, a: WebhookAttempt) -> WebhookAttemptOut:
        return cls(
            attempt=a.attempt,
            status_code=a.status_code,
            error=a.error,
            response_body=a.response_body,
            duration_ms=a.duration_ms,
            created_at=a.created_at,
        )


class WebhookDeliveryOut(BaseModel):
    id: uuid.UUID
    endpoint_id: uuid.UUID
    event_id: uuid.UUID
    event_seq: int
    event_type: str
    status: DeliveryStatus
    attempts: int
    max_attempts: int
    next_attempt_at: dt.datetime | None
    last_status_code: int | None
    last_error: str | None
    delivered_at: dt.datetime | None
    created_at: dt.datetime
    attempt_log: list[WebhookAttemptOut] | None = None

    @classmethod
    def of(cls, d: WebhookDelivery, *, with_attempts: bool = False) -> WebhookDeliveryOut:
        return cls(
            id=d.id,
            endpoint_id=d.endpoint_id,
            event_id=d.event_id,
            event_seq=d.event.seq,
            event_type=d.event.type,
            status=d.status,
            attempts=d.attempts,
            max_attempts=d.max_attempts,
            next_attempt_at=d.next_attempt_at if d.status is DeliveryStatus.PENDING else None,
            last_status_code=d.last_status_code,
            last_error=d.last_error,
            delivered_at=d.delivered_at,
            created_at=d.created_at,
            attempt_log=[WebhookAttemptOut.of(a) for a in d.attempt_log] if with_attempts else None,
        )


class Problem(BaseModel):
    """RFC 9457 problem details."""

    type: str
    title: str
    status: int
    detail: str
    extra: dict[str, Any] | None = None


# --------------------------------------------------------------------------- reconciliation


class ReconciliationRequest(_In):
    """What an idempotent reconciliation upload is fingerprinted on (the file by hash)."""

    account_id: uuid.UUID
    statement_sha256: str
    statement_filename: str | None
    date_window_days: int
    period_start: dt.date | None
    period_end: dt.date | None
    opening_balance: int | None
    closing_balance: int | None


class ReconciliationOut(BaseModel):
    id: uuid.UUID
    seq: int
    account_id: uuid.UUID
    currency: str
    status: ReconciliationStatus
    statement_sha256: str
    statement_filename: str | None
    period_start: dt.date
    period_end: dt.date
    date_window_days: int
    statement_lines: int
    matched: int
    amount_mismatches: int
    statement_only: int
    ledger_only: int
    statement_total: int = Field(description="Sum of statement amounts (signed minor units)")
    ledger_total: int = Field(description="Net ledger movement dated inside the period")
    ledger_opening_balance: int
    ledger_closing_balance: int
    adjusted_opening_balance: int = Field(
        description="Ledger opening balance minus entries dated before the period that "
        "matched a statement line inside it (they cleared at the bank later)"
    )
    adjusted_closing_balance: int = Field(
        description="Ledger closing balance plus entries dated after the period that "
        "matched a statement line inside it; compared with statement_closing_balance"
    )
    statement_opening_balance: int | None
    statement_closing_balance: int | None
    closing_difference: int | None = Field(
        description="statement_closing_balance - adjusted_closing_balance, when one was given"
    )
    created_at: dt.datetime

    @classmethod
    def of(cls, r: ReconciliationRun) -> ReconciliationOut:
        return cls(
            id=r.id,
            seq=r.seq,
            account_id=r.account_id,
            currency=r.currency,
            status=r.status,
            statement_sha256=r.statement_sha256,
            statement_filename=r.statement_filename,
            period_start=r.period_start,
            period_end=r.period_end,
            date_window_days=r.date_window_days,
            statement_lines=r.statement_lines,
            matched=r.matched,
            amount_mismatches=r.amount_mismatches,
            statement_only=r.statement_only,
            ledger_only=r.ledger_only,
            statement_total=r.statement_total,
            ledger_total=r.ledger_total,
            ledger_opening_balance=r.ledger_opening_balance,
            ledger_closing_balance=r.ledger_closing_balance,
            adjusted_opening_balance=r.adjusted_opening_balance,
            adjusted_closing_balance=r.adjusted_closing_balance,
            statement_opening_balance=r.statement_opening_balance,
            statement_closing_balance=r.statement_closing_balance,
            closing_difference=(
                None
                if r.statement_closing_balance is None
                else r.statement_closing_balance - r.adjusted_closing_balance
            ),
            created_at=r.created_at,
        )


class StatementSide(BaseModel):
    line: int
    date: dt.date
    amount: int
    reference: str | None
    description: str | None
    transaction_id: str | None


class LedgerSide(BaseModel):
    entry_id: uuid.UUID
    date: dt.date
    amount: int
    external_ref: str | None


class ReconciliationItemOut(BaseModel):
    position: int
    kind: ReconciliationItemKind
    method: MatchMethod | None
    statement: StatementSide | None
    ledger: LedgerSide | None
    difference: int | None = Field(description="statement amount - ledger amount, when paired")

    @classmethod
    def of(cls, i: ReconciliationItem) -> ReconciliationItemOut:
        statement = ledger = None
        if i.statement_line is not None:
            assert i.statement_date is not None
            assert i.statement_amount is not None
            statement = StatementSide(
                line=i.statement_line,
                date=i.statement_date,
                amount=i.statement_amount,
                reference=i.statement_reference,
                description=i.statement_description,
                transaction_id=i.statement_transaction_id,
            )
        if i.entry_id is not None:
            assert i.ledger_date is not None
            assert i.ledger_amount is not None
            ledger = LedgerSide(
                entry_id=i.entry_id,
                date=i.ledger_date,
                amount=i.ledger_amount,
                external_ref=i.ledger_reference,
            )
        return cls(
            position=i.position,
            kind=i.kind,
            method=i.method,
            statement=statement,
            ledger=ledger,
            difference=i.difference,
        )


# --------------------------------------------------------------------------- API keys


class ApiKeyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    scopes: list[str] = Field(min_length=1, examples=[["ledger:read", "ledger:write"]])
    expires_at: dt.datetime | None = Field(
        default=None, description="Optional expiry (timezone-aware); the key stops working then."
    )


class ApiKeyOut(BaseModel):
    id: uuid.UUID
    public_id: str = Field(description="Non-secret part of the key, shown in logs and lists.")
    name: str
    scopes: list[str]
    created_at: dt.datetime
    expires_at: dt.datetime | None
    revoked_at: dt.datetime | None
    last_used_at: dt.datetime | None = Field(
        description="Refreshed at most once per LEDGER_API_KEY_TOUCH_INTERVAL_SECONDS."
    )

    @classmethod
    def of(cls, k: ApiKey) -> ApiKeyOut:
        return cls(
            id=k.id,
            public_id=k.public_id,
            name=k.name,
            scopes=list(k.scopes),
            created_at=k.created_at,
            expires_at=k.expires_at,
            revoked_at=k.revoked_at,
            last_used_at=k.last_used_at,
        )


class ApiKeyWithSecret(ApiKeyOut):
    """Returned only on create: the key itself is not stored and cannot be read later."""

    key: str


class WhoAmI(BaseModel):
    key_id: uuid.UUID | None
    name: str
    scopes: list[str]
    auth_enabled: bool
