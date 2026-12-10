"""Parse an external statement CSV into signed minor-unit lines. Pure: no I/O.

Format
------
A header row is required; column names are case-insensitive and may use any alias below.

=================  ===============================================  ========
column             aliases                                          required
=================  ===============================================  ========
``date``           ``posted_date``, ``value_date``, ``booking_date``  yes
``amount``         (decimal in major units, e.g. ``-12.34``)        one of
``amount_minor``   (integer minor units, e.g. ``-1234``)            these
``reference``      ``ref``, ``external_ref``                        no
``description``    ``memo``, ``narrative``                          no
``id``             ``transaction_id``, ``txn_id``                   no
=================  ===============================================  ========

Dates are ISO ``YYYY-MM-DD``. Decimal amounts may carry a leading ``+``/``-``, wrap a
negative in parentheses (``(12.34)``) and use ``,`` as a thousands separator; they may not
carry more decimals than the currency has (no silent rounding of money).

Sign convention: a positive amount *increases the account's balance in its normal
direction* (a deposit on a bank asset account, a top-up on a customer wallet liability),
which is how a statement for that account reads. Blank lines are skipped.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from ledger.domain import MAX_AMOUNT, minor_unit_exponent
from ledger.errors import ValidationFailed

MAX_ERRORS_REPORTED = 20
MAX_REFERENCE = 200
MAX_DESCRIPTION = 500

_ALIASES: dict[str, tuple[str, ...]] = {
    "date": ("date", "posted_date", "value_date", "booking_date"),
    "amount": ("amount",),
    "amount_minor": ("amount_minor",),
    "reference": ("reference", "ref", "external_ref"),
    "description": ("description", "memo", "narrative"),
    "id": ("id", "transaction_id", "txn_id"),
}
_DECIMAL_RE = re.compile(r"^[+-]?(\d{1,3}(,\d{3})+|\d+)(\.\d+)?$")


@dataclass(frozen=True, slots=True)
class StatementLine:
    #: 1-based line number in the file (the header is line 1).
    line_no: int
    date: dt.date
    #: Signed minor units; positive raises the account's normal-direction balance.
    amount: int
    reference: str | None = None
    description: str = ""
    transaction_id: str | None = None


class StatementError(ValidationFailed):
    code = "invalid_statement"
    title = "Statement CSV is invalid"


def parse_amount(raw: str, exponent: int) -> int:
    """``"-1,234.5"`` with exponent 2 -> ``-123450``. Raises ``ValueError``."""
    text = raw.strip().replace(" ", "")
    negative = False
    if text.startswith("(") and text.endswith(")"):
        negative, text = True, text[1:-1]
    if not _DECIMAL_RE.match(text):
        raise ValueError(f"not a decimal amount: {raw!r}")
    if text[0] in "+-":
        negative ^= text[0] == "-"
        text = text[1:]
    try:
        value = Decimal(text.replace(",", ""))
    except InvalidOperation as exc:  # pragma: no cover - the regex already filtered
        raise ValueError(f"not a decimal amount: {raw!r}") from exc
    scaled = value.scaleb(exponent)
    if scaled != scaled.to_integral_value():
        raise ValueError(f"{raw!r} has more than {exponent} decimal place(s)")
    minor = int(scaled)
    return -minor if negative else minor


def _parse_minor(raw: str) -> int:
    text = raw.strip()
    if not re.fullmatch(r"[+-]?\d+", text):
        raise ValueError(f"not an integer amount: {raw!r}")
    return int(text)


def _columns(header: list[str]) -> dict[str, int]:
    names = [h.strip().lower() for h in header]
    found: dict[str, int] = {}
    for field, aliases in _ALIASES.items():
        hits = [i for i, n in enumerate(names) if n in aliases]
        if len(hits) > 1:
            raise StatementError(f"header has more than one {field!r} column")
        if hits:
            found[field] = hits[0]
    if "date" not in found:
        raise StatementError("header must have a 'date' column", columns=names)
    if ("amount" in found) == ("amount_minor" in found):
        raise StatementError(
            "header must have exactly one of 'amount' or 'amount_minor'", columns=names
        )
    return found


def parse_statement(text: str, currency: str, *, max_lines: int = 50_000) -> list[StatementLine]:
    """Parse and validate a whole statement; every bad line is reported, not just the first."""
    exponent = minor_unit_exponent(currency)
    reader = csv.reader(io.StringIO(text.removeprefix("﻿")))
    try:
        header = next(reader)
    except StopIteration:
        raise StatementError("statement is empty") from None
    except csv.Error as exc:
        raise StatementError(f"unreadable CSV: {exc}") from exc
    cols = _columns(header)

    lines: list[StatementLine] = []
    errors: list[dict[str, object]] = []
    seen_ids: dict[str, int] = {}

    def fail(line_no: int, msg: str) -> None:
        errors.append({"line": line_no, "error": msg})

    def cell(row: list[str], field: str) -> str:
        i = cols.get(field)
        return row[i].strip() if i is not None and i < len(row) else ""

    try:
        for row in reader:
            line_no = reader.line_num
            if not any(c.strip() for c in row):
                continue
            if len(lines) + len(errors) >= max_lines:
                raise StatementError(f"statement has more than {max_lines} lines")
            try:
                date = dt.date.fromisoformat(cell(row, "date"))
            except ValueError:
                fail(line_no, f"date must be YYYY-MM-DD, got {cell(row, 'date')!r}")
                continue
            try:
                if "amount" in cols:
                    amount = parse_amount(cell(row, "amount"), exponent)
                else:
                    amount = _parse_minor(cell(row, "amount_minor"))
            except ValueError as exc:
                fail(line_no, str(exc))
                continue
            if amount == 0:
                fail(line_no, "amount must not be zero")
                continue
            if abs(amount) > MAX_AMOUNT:
                fail(line_no, "amount exceeds the supported range")
                continue
            reference = cell(row, "reference") or None
            if reference is not None and len(reference) > MAX_REFERENCE:
                fail(line_no, f"reference is longer than {MAX_REFERENCE} characters")
                continue
            txn_id = cell(row, "id") or None
            if txn_id is not None:
                if txn_id in seen_ids:
                    fail(line_no, f"duplicate id {txn_id!r} (first on line {seen_ids[txn_id]})")
                    continue
                seen_ids[txn_id] = line_no
            lines.append(
                StatementLine(
                    line_no=line_no,
                    date=date,
                    amount=amount,
                    reference=reference,
                    description=cell(row, "description")[:MAX_DESCRIPTION],
                    transaction_id=txn_id,
                )
            )
    except csv.Error as exc:
        raise StatementError(f"unreadable CSV near line {reader.line_num}: {exc}") from exc

    if errors:
        raise StatementError(
            f"statement has {len(errors)} invalid line(s)", errors=errors[:MAX_ERRORS_REPORTED]
        )
    if not lines:
        raise StatementError("statement has no transactions")
    return lines
