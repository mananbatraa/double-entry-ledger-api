"""Request and response bodies of the HTTP API."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from ledger.domain import MAX_AMOUNT, AccountType, Direction
from ledger.models import Account, JournalEntry, Posting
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


class Problem(BaseModel):
    """RFC 9457 problem details."""

    type: str
    title: str
    status: int
    detail: str
    extra: dict[str, Any] | None = None
