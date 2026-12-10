"""Run a reconciliation against the database and record it.

Consistency: the ledger side (opening balance plus every entry in the loaded range) is
read with **one** SQL statement, so it comes from a single snapshot even under READ
COMMITTED. Entries committed while the run is in progress are either wholly in it or
wholly out of it, and ``ledger_closing_balance`` always equals the opening balance plus
the period's lines.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import uuid
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import Date, case, cast, func, literal, null, select, union_all
from sqlalchemy.orm import Session

from ledger import metrics
from ledger.domain import (
    Direction,
    EventType,
    ReconciliationItemKind,
    ReconciliationStatus,
)
from ledger.errors import NotFound, ValidationFailed
from ledger.models import JournalEntry, Posting, ReconciliationItem, ReconciliationRun
from ledger.reconciliation.matching import LedgerLine, MatchItem, match
from ledger.reconciliation.statement import StatementLine, parse_statement
from ledger.services.ledger import get_account
from ledger.webhooks import service as webhooks
from ledger.webhooks.payloads import reconciliation_payload

MAX_WINDOW_DAYS = 31


@dataclass(frozen=True, slots=True)
class LedgerSnapshot:
    opening_balance: int
    lines: list[LedgerLine]


def ledger_snapshot(
    s: Session,
    account_id: uuid.UUID,
    normal: Direction,
    *,
    opening_before: dt.date,
    load_from: dt.date,
    load_to: dt.date,
) -> LedgerSnapshot:
    """Opening balance (entries dated before ``opening_before``) and per-entry net amounts
    for entries dated in ``[load_from, load_to]``, from one statement (one snapshot)."""
    signed = case((Posting.direction == normal, Posting.amount), else_=-Posting.amount)
    opening = (
        select(
            literal(True).label("is_opening"),
            null().label("entry_id"),
            literal(0).label("seq"),
            cast(null(), Date).label("effective_date"),
            null().label("external_ref"),
            null().label("description"),
            func.coalesce(func.sum(signed), 0).label("amount"),
        )
        .select_from(Posting)
        .join(JournalEntry, JournalEntry.id == Posting.entry_id)
        .where(Posting.account_id == account_id, JournalEntry.effective_date < opening_before)
    )
    lines = (
        select(
            literal(False),
            JournalEntry.id,
            JournalEntry.seq,
            JournalEntry.effective_date,
            JournalEntry.external_ref,
            JournalEntry.description,
            func.sum(signed),
        )
        .select_from(Posting)
        .join(JournalEntry, JournalEntry.id == Posting.entry_id)
        .where(
            Posting.account_id == account_id,
            JournalEntry.effective_date.between(load_from, load_to),
        )
        .group_by(JournalEntry.id)
    )
    opening_balance = 0
    out: list[LedgerLine] = []
    for is_opening, entry_id, seq, date, ref, desc, amount in s.execute(union_all(opening, lines)):
        if is_opening:
            opening_balance = int(amount)
        elif amount:  # an entry that moves money within the account nets to zero: skip
            out.append(LedgerLine(entry_id, int(seq), date, int(amount), ref, desc or ""))
    out.sort(key=lambda x: (x.date, x.seq))
    return LedgerSnapshot(opening_balance, out)


def _status(
    counts: Counter[ReconciliationItemKind],
    *,
    ledger_opening: int,
    ledger_closing: int,
    statement_opening: int | None,
    statement_closing: int | None,
) -> ReconciliationStatus:
    exceptions = sum(n for k, n in counts.items() if k is not ReconciliationItemKind.MATCHED)
    balances_agree = (statement_opening is None or statement_opening == ledger_opening) and (
        statement_closing is None or statement_closing == ledger_closing
    )
    if exceptions == 0 and balances_agree:
        return ReconciliationStatus.RECONCILED
    return ReconciliationStatus.EXCEPTIONS


def _item_row(run_id: uuid.UUID, position: int, item: MatchItem) -> ReconciliationItem:
    st, lg = item.statement, item.ledger
    return ReconciliationItem(
        run_id=run_id,
        position=position,
        kind=item.kind,
        method=item.method,
        statement_line=st.line_no if st else None,
        statement_date=st.date if st else None,
        statement_amount=st.amount if st else None,
        statement_reference=st.reference if st else None,
        statement_description=st.description if st else None,
        statement_transaction_id=st.transaction_id if st else None,
        entry_id=lg.entry_id if lg else None,
        ledger_date=lg.date if lg else None,
        ledger_amount=lg.amount if lg else None,
        ledger_reference=lg.external_ref if lg else None,
    )


def statement_digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def reconcile(
    s: Session,
    account_id: uuid.UUID,
    statement: Sequence[StatementLine],
    *,
    statement_sha256: str,
    statement_filename: str | None = None,
    window_days: int = 3,
    period_start: dt.date | None = None,
    period_end: dt.date | None = None,
    statement_opening_balance: int | None = None,
    statement_closing_balance: int | None = None,
) -> ReconciliationRun:
    """Match ``statement`` against ``account``'s ledger and persist the run and its items.

    The period defaults to the statement's first and last dates. Entries up to
    ``window_days`` either side of the period are loaded so drift can still match.
    """
    if not 0 <= window_days <= MAX_WINDOW_DAYS:
        raise ValidationFailed(f"date window must be between 0 and {MAX_WINDOW_DAYS} days")
    if not statement:
        raise ValidationFailed("statement has no transactions")
    account = get_account(s, account_id)
    start = period_start or min(x.date for x in statement)
    end = period_end or max(x.date for x in statement)
    if start > end:
        raise ValidationFailed("period_start is after period_end")
    outside = [x.line_no for x in statement if not start <= x.date <= end]
    if outside:
        raise ValidationFailed(
            f"{len(outside)} statement line(s) fall outside the period {start}..{end}",
            lines=outside[:20],
        )

    window = dt.timedelta(days=window_days)
    snap = ledger_snapshot(
        s,
        account.id,
        account.normal_balance,
        opening_before=start,
        load_from=start - window,
        load_to=end + window,
    )
    in_period = [x for x in snap.lines if start <= x.date <= end]
    ledger_total = sum(x.amount for x in in_period)
    ledger_closing = snap.opening_balance + ledger_total
    items = match(statement, snap.lines, period=(start, end), window_days=window_days)
    counts = Counter(i.kind for i in items)
    # Timing: an entry booked before the period that the bank cleared inside it belongs to
    # the statement's period, not to the opening balance (and symmetrically at the end).
    paired = [i.ledger for i in items if i.ledger is not None and i.statement is not None]
    adjusted_opening = snap.opening_balance - sum(x.amount for x in paired if x.date < start)
    adjusted_closing = ledger_closing + sum(x.amount for x in paired if x.date > end)

    run = ReconciliationRun(
        id=uuid.uuid4(),
        account_id=account.id,
        currency=account.currency,
        status=_status(
            counts,
            ledger_opening=adjusted_opening,
            ledger_closing=adjusted_closing,
            statement_opening=statement_opening_balance,
            statement_closing=statement_closing_balance,
        ),
        statement_sha256=statement_sha256,
        statement_filename=statement_filename,
        period_start=start,
        period_end=end,
        date_window_days=window_days,
        statement_lines=len(statement),
        matched=counts[ReconciliationItemKind.MATCHED],
        amount_mismatches=counts[ReconciliationItemKind.AMOUNT_MISMATCH],
        statement_only=counts[ReconciliationItemKind.STATEMENT_ONLY],
        ledger_only=counts[ReconciliationItemKind.LEDGER_ONLY],
        statement_total=sum(x.amount for x in statement),
        ledger_total=ledger_total,
        ledger_opening_balance=snap.opening_balance,
        ledger_closing_balance=ledger_closing,
        adjusted_opening_balance=adjusted_opening,
        adjusted_closing_balance=adjusted_closing,
        statement_opening_balance=statement_opening_balance,
        statement_closing_balance=statement_closing_balance,
    )
    s.add(run)
    s.flush()
    s.add_all(_item_row(run.id, n, item) for n, item in enumerate(items, start=1))
    s.flush()
    webhooks.emit(s, EventType.RECONCILIATION_COMPLETED, reconciliation_payload(run))
    metrics.count(s, metrics.RECONCILIATIONS, status=str(run.status))
    for kind, n in counts.items():
        metrics.count(s, metrics.RECONCILIATION_ITEMS, n, kind=str(kind))
    return run


def reconcile_csv(
    s: Session,
    account_id: uuid.UUID,
    content: bytes,
    *,
    statement_filename: str | None = None,
    window_days: int = 3,
    period_start: dt.date | None = None,
    period_end: dt.date | None = None,
    statement_opening_balance: int | None = None,
    statement_closing_balance: int | None = None,
    max_lines: int = 50_000,
) -> ReconciliationRun:
    """Parse a statement CSV (UTF-8) for ``account`` and reconcile it."""
    account = get_account(s, account_id)
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationFailed("statement must be UTF-8 encoded CSV") from exc
    lines = parse_statement(text, account.currency, max_lines=max_lines)
    return reconcile(
        s,
        account.id,
        lines,
        statement_sha256=statement_digest(content),
        statement_filename=statement_filename,
        window_days=window_days,
        period_start=period_start,
        period_end=period_end,
        statement_opening_balance=statement_opening_balance,
        statement_closing_balance=statement_closing_balance,
    )


def get_run(s: Session, run_id: uuid.UUID) -> ReconciliationRun:
    run = s.get(ReconciliationRun, run_id)
    if run is None:
        raise NotFound(f"reconciliation {run_id} not found")
    return run


def list_runs(
    s: Session, account_id: uuid.UUID, *, limit: int, before_seq: int | None = None
) -> list[ReconciliationRun]:
    """Newest first."""
    get_account(s, account_id)
    q = (
        select(ReconciliationRun)
        .where(ReconciliationRun.account_id == account_id)
        .order_by(ReconciliationRun.seq.desc())
        .limit(limit)
    )
    if before_seq is not None:
        q = q.where(ReconciliationRun.seq < before_seq)
    return list(s.scalars(q))


def list_items(
    s: Session,
    run_id: uuid.UUID,
    *,
    limit: int,
    after_position: int | None = None,
    kinds: Sequence[ReconciliationItemKind] | None = None,
) -> list[ReconciliationItem]:
    get_run(s, run_id)
    q = (
        select(ReconciliationItem)
        .where(ReconciliationItem.run_id == run_id)
        .order_by(ReconciliationItem.position)
        .limit(limit)
    )
    if after_position is not None:
        q = q.where(ReconciliationItem.position > after_position)
    if kinds:
        q = q.where(ReconciliationItem.kind.in_(kinds))
    return list(s.scalars(q))
