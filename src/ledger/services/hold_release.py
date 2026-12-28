"""Giving reserved money back: the part of holds that :mod:`ledger.services.ledger` needs.

Lock order is hold rows first, then account rows by ascending id. The one place that finds
holds while already owning an account (:func:`release_overdue_for`) therefore takes them
with ``SKIP LOCKED`` and never waits, so the two orders cannot deadlock.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Collection
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ledger import metrics
from ledger.domain import EventType, HoldStatus
from ledger.models import Account, Hold
from ledger.webhooks import service as webhooks
from ledger.webhooks.payloads import hold_payload


def db_now(s: Session) -> dt.datetime:
    """Wall clock of the database, so every process judges expiry by the same clock.

    Not ``now()``: that is the transaction's start, which may be before a long lock wait.
    """
    now: dt.datetime = s.scalars(select(func.clock_timestamp())).one()
    return now


def lock_accounts(s: Session, ids: Collection[UUID]) -> dict[UUID, Account]:
    """Lock accounts in the global order (ascending id) so writers never deadlock."""
    rows = s.scalars(
        select(Account)
        .where(Account.id.in_(ids))
        .order_by(Account.id)
        .with_for_update()
        # Overwrite any copy already in the identity map (e.g. loaded unlocked by
        # transfer()); otherwise the overdraft check would run on stale totals.
        .execution_options(populate_existing=True)
    )
    return {a.id: a for a in rows}


def release(s: Session, hold: Hold, source: Account, status: HoldStatus, now: dt.datetime) -> None:
    """End a pending hold without moving money. Both rows must be locked."""
    hold.status = status
    hold.resolved_at = now
    source.held_total -= hold.amount
    source.version += 1
    s.flush()
    event = EventType.HOLD_EXPIRED if status is HoldStatus.EXPIRED else EventType.HOLD_VOIDED
    webhooks.emit(s, event, hold_payload(hold))
    metrics.count(s, metrics.HOLDS, event=status.value)


def release_overdue_for(s: Session, account: Account) -> int:
    """Expire the overdue holds on one locked account; returns how many.

    Called when the account looks short of funds, so money reserved by a hold that has
    already expired is spendable even if the sweeper is behind or not running.
    """
    now = db_now(s)
    holds = s.scalars(
        select(Hold)
        .where(
            Hold.source_account_id == account.id,
            Hold.status == HoldStatus.PENDING,
            Hold.expires_at <= now,
        )
        .order_by(Hold.expires_at, Hold.seq)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    ).all()
    for hold in holds:
        release(s, hold, account, HoldStatus.EXPIRED, now)
    return len(holds)


def expire_batch(s: Session, *, limit: int = 200) -> int:
    """Expire up to ``limit`` overdue holds, oldest first; returns how many.

    Safe to run from several processes at once: each takes different rows.
    """
    now = db_now(s)
    holds = s.scalars(
        select(Hold)
        .where(Hold.status == HoldStatus.PENDING, Hold.expires_at <= now)
        .order_by(Hold.expires_at, Hold.seq)
        .limit(limit)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    ).all()
    accounts = lock_accounts(s, {h.source_account_id for h in holds}) if holds else {}
    for hold in holds:
        release(s, hold, accounts[hold.source_account_id], HoldStatus.EXPIRED, now)
    return len(holds)
