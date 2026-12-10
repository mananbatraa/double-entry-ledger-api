"""Match statement lines against ledger lines. Pure: no I/O, property-tested.

Three passes, strongest evidence first:

1. **Reference.** Statement lines and entries are grouped by (reference, amount), where
   the entry's reference is its ``external_ref``. When a group has no more entries than
   statement lines, every entry in it is accounted for, so they are paired in date order
   whatever the dates. When it has *more* entries than statement lines (the same
   reference and amount booked twice), which entry is meant is ambiguous, and an
   arbitrary pick could steal an entry that another line needs. Those lines wait for
   pass 2, where dates decide.
2. **Amount and date.** Remaining lines pair with entries of exactly the same amount whose
   dates are at most ``window_days`` apart. Per amount, both sides are sorted by date and
   each statement line takes the earliest unmatched entry inside its window. Every window
   has the same width, so this greedy choice finds a *maximum* matching (no pairing could
   match more lines). Together with the rule above, a statement produced from the ledger
   with dates shifted by up to the window always matches completely; a property test
   checks both claims. A line whose reference names entries, none of them for its amount,
   skips this pass: the reference says which transaction it is, so it goes to pass 3
   rather than pairing with an unrelated entry that happens to have its amount.
3. **Reference, any amount.** A line still unmatched whose reference names a remaining
   entry is paired with it (equal amount first, then closest date, then earliest entry).
   With a different amount it is an ``amount_mismatch``: the reference shows it is the
   same transaction, so the difference is the thing to investigate.

What is left over is ``statement_only`` (money the ledger does not know about) or, for
entries dated inside the period, ``ledger_only`` (money the statement never showed).
Entries just outside the period are loaded so that date drift across the boundary can
match, but are not reported when they stay unmatched; they belong to the next statement.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass

from ledger.domain import MatchMethod, ReconciliationItemKind
from ledger.reconciliation.statement import StatementLine


@dataclass(frozen=True, slots=True)
class LedgerLine:
    """One journal entry's net effect on the reconciled account."""

    entry_id: uuid.UUID
    seq: int
    date: dt.date
    #: Signed minor units in the account's normal direction (same convention as statements).
    amount: int
    external_ref: str | None = None
    description: str = ""


@dataclass(frozen=True, slots=True)
class MatchItem:
    kind: ReconciliationItemKind
    statement: StatementLine | None = None
    ledger: LedgerLine | None = None
    method: MatchMethod | None = None

    @property
    def difference(self) -> int | None:
        """Statement amount minus ledger amount, for paired items."""
        if self.statement is None or self.ledger is None:
            return None
        return self.statement.amount - self.ledger.amount


def _pair(s: StatementLine, line: LedgerLine, method: MatchMethod) -> MatchItem:
    kind = (
        ReconciliationItemKind.MATCHED
        if s.amount == line.amount
        else ReconciliationItemKind.AMOUNT_MISMATCH
    )
    return MatchItem(kind, s, line, method)


def match(
    statement: Sequence[StatementLine],
    ledger: Sequence[LedgerLine],
    *,
    period: tuple[dt.date, dt.date],
    window_days: int,
) -> list[MatchItem]:
    """Reconcile ``statement`` against ``ledger``; see the module docstring for the rules."""
    if window_days < 0:
        raise ValueError("window_days must be >= 0")
    start, end = period
    if start > end:
        raise ValueError("period start is after its end")

    items: list[MatchItem] = []
    used: set[uuid.UUID] = set()
    by_date_s = sorted(statement, key=lambda x: (x.date, x.line_no))
    by_date_l = sorted(ledger, key=lambda x: (x.date, x.seq))

    # Pass 1: reference + amount, where the group leaves no choice.
    ledger_groups: dict[tuple[str, int], list[LedgerLine]] = defaultdict(list)
    for line in by_date_l:
        if line.external_ref:
            ledger_groups[(line.external_ref, line.amount)].append(line)
    stmt_groups: dict[tuple[str, int], list[StatementLine]] = defaultdict(list)
    for s in by_date_s:
        if s.reference:
            stmt_groups[(s.reference, s.amount)].append(s)
    paired: set[int] = set()
    for key, lines in stmt_groups.items():
        candidates = ledger_groups.get(key, [])
        if candidates and len(candidates) <= len(lines):
            for s, line in zip(lines, candidates, strict=False):
                used.add(line.entry_id)
                paired.add(s.line_no)
                items.append(_pair(s, line, MatchMethod.REFERENCE))
    rest = [s for s in by_date_s if s.line_no not in paired]

    def open_refs() -> dict[str, list[LedgerLine]]:
        refs: dict[str, list[LedgerLine]] = defaultdict(list)
        for line in by_date_l:
            if line.external_ref and line.entry_id not in used:
                refs[line.external_ref].append(line)
        return refs

    # Pass 2: exact amount within the date window (maximum matching per amount).
    refs = open_refs()

    def eligible(s: StatementLine) -> bool:
        named = refs.get(s.reference or "")
        return not named or any(c.amount == s.amount for c in named)

    open_ledger: dict[int, list[LedgerLine]] = defaultdict(list)
    for line in by_date_l:
        if line.entry_id not in used:
            open_ledger[line.amount].append(line)
    window = dt.timedelta(days=window_days)
    cursor: dict[int, int] = defaultdict(int)  # per amount: first ledger line still usable
    leftover: list[StatementLine] = []
    for s in rest:  # in (date, line_no) order
        if not eligible(s):
            leftover.append(s)
            continue
        group = open_ledger.get(s.amount, [])
        i = cursor[s.amount]
        while i < len(group) and group[i].date < s.date - window:
            i += 1  # too early for this line, so too early for every later one
        if i < len(group) and group[i].date <= s.date + window:
            used.add(group[i].entry_id)
            items.append(_pair(s, group[i], MatchMethod.AMOUNT_DATE))
            i += 1
        else:
            leftover.append(s)
        cursor[s.amount] = i

    # Pass 3: reference with any amount or date.
    refs = open_refs()
    for s in sorted(leftover, key=lambda x: (x.date, x.line_no)):
        candidates = [c for c in refs.get(s.reference or "", ()) if c.entry_id not in used]
        if not candidates:
            items.append(MatchItem(ReconciliationItemKind.STATEMENT_ONLY, statement=s))
            continue
        best = min(
            candidates,
            key=lambda c: (c.amount != s.amount, abs((c.date - s.date).days), c.seq),
        )
        used.add(best.entry_id)
        items.append(_pair(s, best, MatchMethod.REFERENCE))

    for line in sorted(ledger, key=lambda x: (x.date, x.seq)):
        if line.entry_id not in used and start <= line.date <= end:
            items.append(MatchItem(ReconciliationItemKind.LEDGER_ONLY, ledger=line))

    def order(item: MatchItem) -> tuple[dt.date, int, int]:
        if item.statement is not None:
            return (item.statement.date, 0, item.statement.line_no)
        assert item.ledger is not None
        return (item.ledger.date, 1, item.ledger.seq)

    return sorted(items, key=order)
