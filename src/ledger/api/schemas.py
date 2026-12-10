"""Request and response bodies of the HTTP API."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from ledger.domain import MAX_AMOUNT, AccountType, DeliveryStatus, Direction
from ledger.models import (
    Account,
    JournalEntry,
    Posting,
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

    @classmethod
    def current(cls, a: Account) -> BalanceOut:
        return cls(
            account_id=a.id,
            currency=a.currency,
            as_of=None,
            balance=a.balance,
            debit_total=a.debit_total,
            credit_total=a.credit_total,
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


class WebhookEndpointOut(BaseModel):
    id: uuid.UUID
    url: str
    description: str
    event_types: list[str]
    enabled: bool
    disabled_reason: str | None
    previous_secret_expires_at: dt.datetime | None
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
