"""Pure double-entry rules, free of I/O so they can be property-tested in isolation.

Amounts are integers in the currency's minor unit (cents for USD). Floating point never
touches money in this codebase.
"""

from __future__ import annotations

import enum
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from uuid import UUID

from ledger.errors import UnbalancedEntry, ValidationFailed

#: Postgres ``bigint`` ceiling; any single amount or running total must stay below it.
MAX_AMOUNT = 2**63 - 1
CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


class Direction(enum.StrEnum):
    DEBIT = "debit"
    CREDIT = "credit"

    def opposite(self) -> Direction:
        return Direction.CREDIT if self is Direction.DEBIT else Direction.DEBIT


class AccountType(enum.StrEnum):
    """The five classic account types and the side that increases each one."""

    ASSET = "asset"
    LIABILITY = "liability"
    EQUITY = "equity"
    REVENUE = "revenue"
    EXPENSE = "expense"

    @property
    def normal_balance(self) -> Direction:
        if self in (AccountType.ASSET, AccountType.EXPENSE):
            return Direction.DEBIT
        return Direction.CREDIT


class DeliveryStatus(enum.StrEnum):
    """Lifecycle of one webhook event sent to one endpoint."""

    PENDING = "pending"  # waiting for its next attempt (or in flight under a lease)
    SUCCEEDED = "succeeded"
    DEAD = "dead"  # gave up: attempts exhausted, endpoint gone (410) or disabled


class HoldStatus(enum.StrEnum):
    """Lifecycle of an authorization hold; everything but ``PENDING`` is final."""

    PENDING = "pending"  # funds are reserved
    CAPTURED = "captured"  # a journal entry moved the money
    VOIDED = "voided"  # released by the caller
    EXPIRED = "expired"  # released because its deadline passed


class EventType(enum.StrEnum):
    ACCOUNT_CREATED = "account.created"
    ENTRY_POSTED = "entry.posted"
    ENTRY_REVERSED = "entry.reversed"
    HOLD_CREATED = "hold.created"
    HOLD_CAPTURED = "hold.captured"
    HOLD_VOIDED = "hold.voided"
    HOLD_EXPIRED = "hold.expired"
    RECONCILIATION_COMPLETED = "reconciliation.completed"
    PING = "ping"


class ReconciliationStatus(enum.StrEnum):
    RECONCILED = "reconciled"  # every line matched and the stated balances agree
    EXCEPTIONS = "exceptions"  # something needs a human: see the run's items


class ReconciliationItemKind(enum.StrEnum):
    MATCHED = "matched"
    AMOUNT_MISMATCH = "amount_mismatch"  # same reference, different amount
    STATEMENT_ONLY = "statement_only"  # on the statement, missing from the ledger
    LEDGER_ONLY = "ledger_only"  # in the ledger for the period, missing from the statement


class MatchMethod(enum.StrEnum):
    REFERENCE = "reference"  # statement reference == entry external_ref
    AMOUNT_DATE = "amount_date"  # same amount, dates within the window


#: ISO 4217 minor-unit exponents that differ from the usual 2.
_EXPONENTS = {
    **dict.fromkeys(("BIF", "CLP", "DJF", "GNF", "ISK", "JPY", "KMF", "KRW"), 0),
    **dict.fromkeys(("PYG", "RWF", "UGX", "VND", "VUV", "XAF", "XOF", "XPF"), 0),
    **dict.fromkeys(("BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"), 3),
}


def minor_unit_exponent(currency: str) -> int:
    """Digits after the decimal point in ``currency`` (2 for USD, 0 for JPY, 3 for KWD)."""
    return _EXPONENTS.get(validate_currency(currency), 2)


@dataclass(frozen=True, slots=True)
class PostingSpec:
    account_id: UUID
    direction: Direction
    amount: int
    currency: str


def signed_balance(normal: Direction, debit_total: int, credit_total: int) -> int:
    """Balance of an account in its normal direction (positive = the usual state)."""
    if normal is Direction.DEBIT:
        return debit_total - credit_total
    return credit_total - debit_total


def balance_delta(normal: Direction, direction: Direction, amount: int) -> int:
    """How much a posting changes an account's normal-direction balance."""
    return amount if direction is normal else -amount


def validate_currency(code: str) -> str:
    if not CURRENCY_RE.match(code):
        raise ValidationFailed(f"currency must be a 3-letter ISO 4217 code, got {code!r}")
    return code


def validate_postings(postings: Iterable[PostingSpec]) -> list[PostingSpec]:
    """Check the double-entry invariants of one journal entry.

    * at least two postings,
    * every amount is a positive integer that fits in ``bigint``,
    * debits equal credits separately for every currency in the entry.

    Returns the postings as a list so callers can iterate again.
    """
    items = list(postings)
    if len(items) < 2:
        raise UnbalancedEntry("a journal entry needs at least two postings")
    net: dict[str, int] = defaultdict(int)
    for p in items:
        validate_currency(p.currency)
        if isinstance(p.amount, bool) or not isinstance(p.amount, int):
            raise ValidationFailed("amounts must be integers in minor units")
        if p.amount <= 0:
            raise ValidationFailed("posting amounts must be positive; use direction for sign")
        if p.amount > MAX_AMOUNT:
            raise ValidationFailed("posting amount exceeds the supported range")
        net[p.currency] += p.amount if p.direction is Direction.DEBIT else -p.amount
    unbalanced = {cur: n for cur, n in net.items() if n != 0}
    if unbalanced:
        detail = ", ".join(f"{cur} off by {n:+d}" for cur, n in sorted(unbalanced.items()))
        raise UnbalancedEntry(
            f"debits must equal credits per currency ({detail})", imbalance=unbalanced
        )
    return items


def net_by_account(postings: Iterable[PostingSpec]) -> Mapping[UUID, tuple[int, int]]:
    """Sum postings into ``(debits, credits)`` per account."""
    out: dict[UUID, list[int]] = defaultdict(lambda: [0, 0])
    for p in postings:
        out[p.account_id][0 if p.direction is Direction.DEBIT else 1] += p.amount
    return {k: (v[0], v[1]) for k, v in out.items()}


def reversal_of(postings: Iterable[PostingSpec]) -> list[PostingSpec]:
    """The postings that exactly undo ``postings``."""
    return [
        PostingSpec(p.account_id, p.direction.opposite(), p.amount, p.currency) for p in postings
    ]
