"""Authorization holds (two-phase transfers).

``create_hold`` reserves money on the source account: its balance does not change, but its
*available* balance (balance minus holds) drops, and no other entry or hold can spend the
reserved part. A hold then ends exactly once:

* **captured**: a journal entry moves up to the held amount and the rest is released,
* **voided**: the caller releases it,
* **expired**: its deadline passed (``expire_batch``, or on demand when funds are short).

Until capture nothing is posted, so holds never appear in postings, statements or the
trial balance.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ledger import metrics
from ledger.domain import MAX_AMOUNT, EventType, HoldStatus, PostingSpec
from ledger.errors import (
    HoldExpired,
    HoldNotPending,
    InsufficientFunds,
    NotFound,
    ValidationFailed,
)
from ledger.models import Account, Hold
from ledger.services.hold_release import db_now, lock_accounts, release, release_overdue_for
from ledger.services.ledger import post_entry, require_same_normal_side
from ledger.webhooks import service as webhooks
from ledger.webhooks.payloads import hold_payload


def create_hold(
    s: Session,
    *,
    source_id: uuid.UUID,
    destination_id: uuid.UUID,
    amount: int,
    expires_in: dt.timedelta,
    description: str = "",
    external_ref: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> Hold:
    """Reserve ``amount`` on ``source`` for a later capture into ``destination``."""
    if source_id == destination_id:
        raise ValidationFailed("source and destination must differ")
    if not 0 < amount <= MAX_AMOUNT:
        raise ValidationFailed("hold amount must be positive and within the supported range")
    if expires_in <= dt.timedelta(0):
        raise ValidationFailed("a hold must expire in the future")
    # The destination is locked too: the foreign key would lock its row anyway, later and
    # out of order.
    accounts = lock_accounts(s, {source_id, destination_id})
    missing = [str(i) for i in (source_id, destination_id) if i not in accounts]
    if missing:
        raise NotFound(f"unknown account(s): {', '.join(missing)}", accounts=missing)
    source, destination = accounts[source_id], accounts[destination_id]
    # Everything that would make the capture impossible is refused now, not at capture.
    require_same_normal_side(source, destination)
    _reserve(s, source, amount)

    hold = Hold(
        id=uuid.uuid4(),
        source_account_id=source.id,
        destination_account_id=destination.id,
        amount=amount,
        currency=source.currency,
        status=HoldStatus.PENDING,
        description=description,
        external_ref=external_ref,
        metadata_=metadata or {},
        expires_at=db_now(s) + expires_in,
    )
    s.add(hold)
    s.flush()
    webhooks.emit(s, EventType.HOLD_CREATED, hold_payload(hold))
    metrics.count(s, metrics.HOLDS, event="created")
    return hold


def _reserve(s: Session, account: Account, amount: int) -> None:
    if not account.allow_negative and account.available < amount:
        release_overdue_for(s, account)
        if account.available < amount:
            raise InsufficientFunds(
                f"account {account.code} has {account.available} {account.currency} available "
                f"(balance {account.balance}, held {account.held_total}); cannot hold {amount}",
                account_id=str(account.id),
                balance=account.balance,
                held=account.held_total,
                available=account.available,
            )
    if account.held_total + amount > MAX_AMOUNT:
        raise ValidationFailed(f"account {account.code} holds would overflow")
    account.held_total += amount
    account.version += 1


def _lock_pending(s: Session, hold_id: uuid.UUID) -> Hold:
    """Lock a hold that is about to end; concurrent capture/void/expiry queue here."""
    hold = s.scalar(
        select(Hold)
        .where(Hold.id == hold_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if hold is None:
        raise NotFound(f"hold {hold_id} not found")
    if hold.status is HoldStatus.EXPIRED:
        raise HoldExpired(f"hold {hold_id} expired at {hold.expires_at.isoformat()}")
    if hold.status is not HoldStatus.PENDING:
        raise HoldNotPending(
            f"hold {hold_id} was already {hold.status.value}",
            hold_status=hold.status.value,
            entry_id=str(hold.entry_id) if hold.entry_id else None,
        )
    return hold


def capture_hold(
    s: Session,
    hold_id: uuid.UUID,
    *,
    amount: int | None = None,
    description: str | None = None,
    effective_date: dt.date | None = None,
    metadata: dict[str, Any] | None = None,
) -> Hold:
    """Post the held transfer (all of it, or ``amount``) and release whatever is left."""
    hold = _lock_pending(s, hold_id)
    captured = hold.amount if amount is None else amount
    if not 0 < captured <= hold.amount:
        raise ValidationFailed(
            f"capture amount must be between 1 and the held {hold.amount}", held=hold.amount
        )
    now = db_now(s)
    if hold.expires_at <= now:  # even if nothing has swept it yet
        raise HoldExpired(f"hold {hold_id} expired at {hold.expires_at.isoformat()}")
    source = s.get_one(Account, hold.source_account_id)
    entry = post_entry(
        s,
        postings=[
            PostingSpec(
                hold.source_account_id, source.normal_balance.opposite(), captured, hold.currency
            ),
            PostingSpec(
                hold.destination_account_id, source.normal_balance, captured, hold.currency
            ),
        ],
        description=hold.description if description is None else description,
        external_ref=hold.external_ref,
        effective_date=effective_date,
        metadata=metadata,
        release_held={hold.source_account_id: hold.amount},
    )
    hold.status = HoldStatus.CAPTURED
    hold.captured_amount = captured
    hold.entry_id = entry.id
    hold.resolved_at = now
    s.flush()
    webhooks.emit(s, EventType.HOLD_CAPTURED, hold_payload(hold))
    metrics.count(s, metrics.HOLDS, event="captured")
    return hold


def void_hold(s: Session, hold_id: uuid.UUID) -> Hold:
    """Release a pending hold without moving money."""
    hold = _lock_pending(s, hold_id)
    source = lock_accounts(s, {hold.source_account_id})[hold.source_account_id]
    release(s, hold, source, HoldStatus.VOIDED, db_now(s))
    return hold


def get_hold(s: Session, hold_id: uuid.UUID) -> Hold:
    hold = s.get(Hold, hold_id)
    if hold is None:
        raise NotFound(f"hold {hold_id} not found")
    return hold


def list_holds(
    s: Session,
    *,
    limit: int,
    after_seq: int | None = None,
    account_id: uuid.UUID | None = None,
    status: HoldStatus | None = None,
    external_ref: str | None = None,
) -> list[Hold]:
    """Holds in creation order; ``account_id`` is the account whose money is reserved."""
    q = select(Hold).order_by(Hold.seq).limit(limit)
    if after_seq is not None:
        q = q.where(Hold.seq > after_seq)
    if account_id is not None:
        q = q.where(Hold.source_account_id == account_id)
    if status is not None:
        q = q.where(Hold.status == status)
    if external_ref is not None:
        q = q.where(Hold.external_ref == external_ref)
    return list(s.scalars(q))
