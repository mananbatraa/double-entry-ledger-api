"""Ledger operations. Every function takes an open :class:`Session` inside a transaction;
the caller (API handler or CLI) owns commit/rollback via :meth:`Database.transact`.

Concurrency model
-----------------
Posting an entry locks every touched account row with ``SELECT ... FOR UPDATE`` in
ascending id order. Locking in one global order means two entries that share accounts
always queue instead of deadlocking, and the balance check plus the balance update happen
while no one else can move those accounts. The database backs this up with a CHECK
constraint (no overdraft), a deferred constraint trigger (every entry balances per
currency at commit) and triggers that reject UPDATE/DELETE on journal rows. Holds
(:mod:`ledger.services.holds`) reserve part of a balance; the overdraft rule counts it as
spent.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ledger import metrics
from ledger.domain import (
    MAX_AMOUNT,
    AccountType,
    Direction,
    EventType,
    HoldStatus,
    PostingSpec,
    net_by_account,
    reversal_of,
    signed_balance,
    validate_currency,
    validate_postings,
)
from ledger.errors import (
    AlreadyReversed,
    Conflict,
    CurrencyMismatch,
    InsufficientFunds,
    NotFound,
    ValidationFailed,
)
from ledger.models import Account, Hold, JournalEntry, Posting
from ledger.services.hold_release import lock_accounts, release_overdue_for
from ledger.webhooks import service as webhooks
from ledger.webhooks.payloads import account_payload, entry_payload


def _utc_today() -> dt.date:
    return dt.datetime.now(dt.UTC).date()


# --------------------------------------------------------------------------- accounts


def create_account(
    s: Session,
    *,
    code: str,
    name: str,
    type: AccountType,
    currency: str,
    allow_negative: bool = False,
    metadata: dict[str, Any] | None = None,
) -> Account:
    validate_currency(currency)
    if s.scalar(select(Account.id).where(Account.code == code)) is not None:
        raise Conflict(f"an account with code {code!r} already exists", code_field=code)
    account = Account(
        id=uuid.uuid4(),
        code=code,
        name=name,
        type=type,
        normal_balance=type.normal_balance,
        currency=currency,
        allow_negative=allow_negative,
        debit_total=0,
        credit_total=0,
        version=0,
        metadata_=metadata or {},
    )
    s.add(account)
    try:
        with s.begin_nested():
            s.flush()
    except IntegrityError as exc:  # lost a race on the unique code
        raise Conflict(f"an account with code {code!r} already exists") from exc
    webhooks.emit(s, EventType.ACCOUNT_CREATED, account_payload(account))
    return account


def get_account(s: Session, account_id: uuid.UUID) -> Account:
    account = s.get(Account, account_id)
    if account is None:
        raise NotFound(f"account {account_id} not found")
    return account


def get_account_by_code(s: Session, code: str) -> Account:
    account = s.scalar(select(Account).where(Account.code == code))
    if account is None:
        raise NotFound(f"account {code!r} not found")
    return account


def list_accounts(
    s: Session, *, limit: int, after_code: str | None = None, currency: str | None = None
) -> list[Account]:
    q = select(Account).order_by(Account.code).limit(limit)
    if after_code is not None:
        q = q.where(Account.code > after_code)
    if currency is not None:
        q = q.where(Account.currency == currency)
    return list(s.scalars(q))


# --------------------------------------------------------------------------- entries


def post_entry(
    s: Session,
    *,
    postings: Sequence[PostingSpec],
    description: str = "",
    external_ref: str | None = None,
    effective_date: dt.date | None = None,
    metadata: dict[str, Any] | None = None,
    reverses_entry_id: uuid.UUID | None = None,
    release_held: Mapping[uuid.UUID, int] | None = None,
) -> JournalEntry:
    """Validate and record a balanced journal entry, updating account balances atomically.

    ``release_held`` gives reserved money back to accounts in the same step, so capturing
    a hold spends exactly what that hold set aside.
    """
    items = validate_postings(postings)
    per_account = net_by_account(items)

    ids = sorted(per_account)
    locked = lock_accounts(s, ids)
    missing = [str(i) for i in ids if i not in locked]
    if missing:
        raise NotFound(f"unknown account(s): {', '.join(missing)}", accounts=missing)

    for p in items:
        acct = locked[p.account_id]
        if acct.currency != p.currency:
            raise CurrencyMismatch(
                f"account {acct.code} is {acct.currency}, posting is {p.currency}",
                account_id=str(acct.id),
            )

    for acct_id, (debits, credits) in per_account.items():
        acct = locked[acct_id]
        new_debits = acct.debit_total + debits
        new_credits = acct.credit_total + credits
        if new_debits > MAX_AMOUNT or new_credits > MAX_AMOUNT:
            raise ValidationFailed(f"account {acct.code} totals would overflow")
        if release_held:
            acct.held_total -= release_held.get(acct_id, 0)
        before = acct.balance
        after = signed_balance(acct.normal_balance, new_debits, new_credits)
        if not acct.allow_negative and after < acct.held_total and after < before:
            # Money behind holds that have already expired is spendable.
            release_overdue_for(s, acct)
            if after < acct.held_total:
                held = f" ({acct.held_total} of it held)" if acct.held_total else ""
                raise InsufficientFunds(
                    f"account {acct.code} has balance {before} {acct.currency}{held}; "
                    f"this entry would take it to {after}",
                    account_id=str(acct.id),
                    balance=before,
                    held=acct.held_total,
                    available=acct.available,
                )
        acct.debit_total = new_debits
        acct.credit_total = new_credits
        acct.version += 1

    entry = JournalEntry(
        id=uuid.uuid4(),
        description=description,
        external_ref=external_ref,
        effective_date=effective_date or _utc_today(),
        reverses_entry_id=reverses_entry_id,
        metadata_=metadata or {},
    )
    entry.postings = [
        Posting(
            id=uuid.uuid4(),
            account_id=p.account_id,
            direction=p.direction,
            amount=p.amount,
            currency=p.currency,
        )
        for p in items
    ]
    s.add(entry)
    s.flush()
    # Outbox: the event commits (or rolls back) together with the entry.
    kind = EventType.ENTRY_REVERSED if reverses_entry_id else EventType.ENTRY_POSTED
    webhooks.emit(s, kind, entry_payload(entry))
    metrics.count(s, metrics.ENTRIES, kind="reversal" if reverses_entry_id else "posted")
    volume: dict[str, int] = {}
    for p in items:
        if p.direction is Direction.DEBIT:
            volume[p.currency] = volume.get(p.currency, 0) + p.amount
    for currency, amount in volume.items():
        metrics.count(s, metrics.VOLUME, amount, currency=currency)
    return entry


def require_same_normal_side(src: Account, dst: Account) -> None:
    """A two-leg transfer lowers ``src`` and raises ``dst``; see :func:`transfer`."""
    if src.currency != dst.currency:
        raise CurrencyMismatch(
            f"account {src.code} is {src.currency}, account {dst.code} is {dst.currency}",
            account_id=str(dst.id),
        )
    if src.normal_balance != dst.normal_balance:
        raise ValidationFailed(
            f"{src.code} is {src.normal_balance}-normal and {dst.code} is "
            f"{dst.normal_balance}-normal; post a journal entry with explicit directions"
        )


def transfer(
    s: Session,
    *,
    source_id: uuid.UUID,
    destination_id: uuid.UUID,
    amount: int,
    currency: str | None = None,
    description: str = "",
    external_ref: str | None = None,
    effective_date: dt.date | None = None,
    metadata: dict[str, Any] | None = None,
) -> JournalEntry:
    """Move ``amount`` of value from ``source`` to ``destination``.

    The source's balance goes down and the destination's goes up, each in its own normal
    direction. That is only a balanced debit/credit pair when both accounts share a normal
    side (wallet to wallet, cash to bank). Mixed pairs, such as funding a customer
    liability from a bank asset, raise both balances and must be posted as an explicit
    journal entry instead.
    """
    if source_id == destination_id:
        raise ValidationFailed("source and destination must differ")
    src = get_account(s, source_id)
    dst = get_account(s, destination_id)
    require_same_normal_side(src, dst)
    cur = currency or src.currency
    src_dir = src.normal_balance.opposite()
    dst_dir = dst.normal_balance
    return post_entry(
        s,
        postings=[
            PostingSpec(src.id, src_dir, amount, cur),
            PostingSpec(dst.id, dst_dir, amount, cur),
        ],
        description=description,
        external_ref=external_ref,
        effective_date=effective_date,
        metadata=metadata,
    )


def get_entry(s: Session, entry_id: uuid.UUID) -> JournalEntry:
    entry = s.get(JournalEntry, entry_id)
    if entry is None:
        raise NotFound(f"journal entry {entry_id} not found")
    return entry


def reverse_entry(
    s: Session,
    entry_id: uuid.UUID,
    *,
    description: str | None = None,
    effective_date: dt.date | None = None,
    metadata: dict[str, Any] | None = None,
) -> JournalEntry:
    """Undo an entry by posting its mirror image. History is never rewritten.

    The reversal takes effect today, or on the original's date if that is still ahead. It
    can never predate the original: every balance as of a day in between would then show
    the money leaving before it arrived, even below zero on a no-overdraft account.
    """
    original = s.scalar(
        select(JournalEntry)
        .where(JournalEntry.id == entry_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if original is None:
        raise NotFound(f"journal entry {entry_id} not found")
    if original.reverses_entry_id is not None:
        raise Conflict("a reversal entry cannot itself be reversed; post a new entry instead")
    existing = s.scalar(select(JournalEntry.id).where(JournalEntry.reverses_entry_id == entry_id))
    if existing is not None:
        raise AlreadyReversed(
            f"journal entry {entry_id} was already reversed by {existing}",
            reversal_id=str(existing),
        )
    if effective_date is None:
        effective_date = max(_utc_today(), original.effective_date)
    elif effective_date < original.effective_date:
        raise ValidationFailed(
            f"a reversal cannot take effect on {effective_date}, before the entry it "
            f"reverses ({original.effective_date})",
            original_effective_date=original.effective_date.isoformat(),
        )
    specs = [
        PostingSpec(p.account_id, p.direction, p.amount, p.currency) for p in original.postings
    ]
    return post_entry(
        s,
        postings=reversal_of(specs),
        description=description or f"Reversal of {entry_id}",
        external_ref=original.external_ref,
        effective_date=effective_date,
        metadata=metadata,
        reverses_entry_id=entry_id,
    )


def list_entries(
    s: Session,
    *,
    limit: int,
    after_seq: int | None = None,
    account_id: uuid.UUID | None = None,
    external_ref: str | None = None,
) -> list[JournalEntry]:
    q = select(JournalEntry).order_by(JournalEntry.seq).limit(limit)
    if after_seq is not None:
        q = q.where(JournalEntry.seq > after_seq)
    if external_ref is not None:
        q = q.where(JournalEntry.external_ref == external_ref)
    if account_id is not None:
        q = q.where(
            JournalEntry.id.in_(select(Posting.entry_id).where(Posting.account_id == account_id))
        )
    return list(s.scalars(q))


def list_postings(
    s: Session, account_id: uuid.UUID, *, limit: int, after_seq: int | None = None
) -> list[Posting]:
    get_account(s, account_id)
    q = select(Posting).where(Posting.account_id == account_id).order_by(Posting.seq).limit(limit)
    if after_seq is not None:
        q = q.where(Posting.seq > after_seq)
    return list(s.scalars(q))


# --------------------------------------------------------------------------- reporting


@dataclass(frozen=True, slots=True)
class BalanceAsOf:
    account: Account
    as_of: dt.date
    debit_total: int
    credit_total: int

    @property
    def balance(self) -> int:
        return signed_balance(self.account.normal_balance, self.debit_total, self.credit_total)


def balance_as_of(s: Session, account_id: uuid.UUID, as_of: dt.date) -> BalanceAsOf:
    """Historical balance from the immutable postings (by entry effective date)."""
    account = get_account(s, account_id)
    debit = func.coalesce(
        func.sum(case((Posting.direction == Direction.DEBIT, Posting.amount), else_=0)), 0
    )
    credit = func.coalesce(
        func.sum(case((Posting.direction == Direction.CREDIT, Posting.amount), else_=0)), 0
    )
    row = s.execute(
        select(debit, credit)
        .join(JournalEntry, JournalEntry.id == Posting.entry_id)
        .where(Posting.account_id == account_id, JournalEntry.effective_date <= as_of)
    ).one()
    return BalanceAsOf(account, as_of, int(row[0]), int(row[1]))


@dataclass(frozen=True, slots=True)
class TrialBalanceLine:
    currency: str
    debit_total: int
    credit_total: int

    @property
    def balanced(self) -> bool:
        return self.debit_total == self.credit_total


def trial_balance(s: Session) -> list[TrialBalanceLine]:
    """Sum of all debits and credits per currency. In a correct ledger these are equal."""
    rows = s.execute(
        select(Account.currency, func.sum(Account.debit_total), func.sum(Account.credit_total))
        .group_by(Account.currency)
        .order_by(Account.currency)
    )
    return [TrialBalanceLine(cur, int(d), int(c)) for cur, d, c in rows]


@dataclass(frozen=True, slots=True)
class IntegrityReport:
    accounts_checked: int
    drifted_accounts: list[dict[str, Any]]
    unbalanced_entries: list[str]
    #: Accounts whose ``held_total`` is not the sum of their pending holds.
    drifted_holds: list[dict[str, Any]]

    @property
    def ok(self) -> bool:
        return not (self.drifted_accounts or self.unbalanced_entries or self.drifted_holds)


def verify_integrity(s: Session) -> IntegrityReport:
    """Recompute every cached balance from postings and holds, and re-check every entry.

    Several queries: run it in a ``REPEATABLE READ`` transaction, or writes committed
    between them look like drift.
    """
    sums: dict[uuid.UUID, list[int]] = defaultdict(lambda: [0, 0])
    for acct_id, direction, total in s.execute(
        select(Posting.account_id, Posting.direction, func.sum(Posting.amount)).group_by(
            Posting.account_id, Posting.direction
        )
    ):
        sums[acct_id][0 if direction is Direction.DEBIT else 1] = int(total)
    pending: dict[uuid.UUID, int] = {
        account_id: int(total)
        for account_id, total in s.execute(
            select(Hold.source_account_id, func.sum(Hold.amount))
            .where(Hold.status == HoldStatus.PENDING)
            .group_by(Hold.source_account_id)
        )
    }
    drifted: list[dict[str, Any]] = []
    drifted_holds: list[dict[str, Any]] = []
    accounts = list(s.scalars(select(Account)))
    for a in accounts:
        d, c = sums.get(a.id, [0, 0])
        if (d, c) != (a.debit_total, a.credit_total):
            drifted.append(
                {
                    "account_id": str(a.id),
                    "code": a.code,
                    "cached": [a.debit_total, a.credit_total],
                    "computed": [d, c],
                }
            )
        if a.held_total != pending.get(a.id, 0):
            drifted_holds.append(
                {
                    "account_id": str(a.id),
                    "code": a.code,
                    "cached": a.held_total,
                    "computed": pending.get(a.id, 0),
                }
            )
    signed = case((Posting.direction == Direction.DEBIT, Posting.amount), else_=-Posting.amount)
    unbalanced = s.scalars(
        select(Posting.entry_id)
        .group_by(Posting.entry_id, Posting.currency)
        .having(func.sum(signed) != 0)
    )
    return IntegrityReport(
        len(accounts), drifted, sorted({str(e) for e in unbalanced}), drifted_holds
    )
