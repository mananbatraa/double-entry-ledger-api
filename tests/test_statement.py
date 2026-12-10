"""Statement CSV parsing (pure)."""

from __future__ import annotations

import datetime as dt

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ledger.domain import minor_unit_exponent
from ledger.reconciliation.statement import StatementError, parse_amount, parse_statement


@pytest.mark.parametrize(
    ("raw", "exp", "expected"),
    [
        ("12.34", 2, 1234),
        ("-12.34", 2, -1234),
        ("+0.5", 2, 50),
        ("(12.34)", 2, -1234),
        ("1,234,567.89", 2, 123456789),
        ("7", 2, 700),
        ("1500", 0, 1500),
        ("1.234", 3, 1234),
        (" 3.10 ", 2, 310),
    ],
)
def test_parse_amount(raw: str, exp: int, expected: int) -> None:
    assert parse_amount(raw, exp) == expected


@pytest.mark.parametrize("raw", ["1.234", "12,34", "1e3", "abc", "", "--1", "1,23.00", "(-1)x"])
def test_parse_amount_rejects(raw: str) -> None:
    with pytest.raises(ValueError):
        parse_amount(raw, 2)


def test_jpy_rejects_decimals() -> None:
    with pytest.raises(ValueError, match="0 decimal"):
        parse_amount("10.5", minor_unit_exponent("JPY"))


@given(st.integers(min_value=-(10**15), max_value=10**15), st.sampled_from([0, 2, 3]))
def test_amount_round_trip(minor: int, exp: int) -> None:
    sign = "-" if minor < 0 else ""
    digits = str(abs(minor)).rjust(exp + 1, "0")
    text = f"{sign}{digits[:-exp]}.{digits[-exp:]}" if exp else f"{sign}{digits}"
    assert parse_amount(text, exp) == minor


def test_parse_statement_aliases_bom_and_blank_lines() -> None:
    text = (
        "﻿Posted_Date,Memo,Amount,Ref,Transaction_ID\n"
        "2026-12-01,Coffee,-4.50,R1,t1\n"
        "\n"
        '2026-12-02,Salary,"1,000.00",,t2\n'
    )
    lines = parse_statement(text, "USD")
    assert [(x.line_no, x.date, x.amount, x.reference, x.transaction_id) for x in lines] == [
        (2, dt.date(2026, 12, 1), -450, "R1", "t1"),
        (4, dt.date(2026, 12, 2), 100000, None, "t2"),
    ]
    assert lines[0].description == "Coffee"


def test_amount_minor_column() -> None:
    lines = parse_statement("date,amount_minor\n2026-12-01,-1234\n", "USD")
    assert lines[0].amount == -1234


def test_every_bad_line_is_reported() -> None:
    text = (
        "date,amount,id\n"
        "2026-13-01,1.00,a\n"
        "2026-12-01,1.001,b\n"
        "2026-12-01,0,c\n"
        "2026-12-01,2.00,d\n"
        "2026-12-02,2.00,d\n"
    )
    with pytest.raises(StatementError) as info:
        parse_statement(text, "USD")
    errors = info.value.extra["errors"]
    assert [e["line"] for e in errors] == [2, 3, 4, 6]
    assert "duplicate id 'd' (first on line 5)" in errors[3]["error"]


@pytest.mark.parametrize(
    ("text", "msg"),
    [
        ("", "empty"),
        ("amount\n1.00\n", "'date' column"),
        ("date,amount,amount_minor\n2026-12-01,1,100\n", "exactly one"),
        ("date,description\n2026-12-01,x\n", "exactly one"),
        ("date,ref,reference,amount\n", "more than one 'reference'"),
        ("date,amount\n", "no transactions"),
    ],
)
def test_structural_errors(text: str, msg: str) -> None:
    with pytest.raises(StatementError, match=msg):
        parse_statement(text, "USD")


def test_max_lines() -> None:
    text = "date,amount\n" + "2026-12-01,1.00\n" * 4
    assert len(parse_statement(text, "USD", max_lines=4)) == 4
    with pytest.raises(StatementError, match="more than 3 lines"):
        parse_statement(text, "USD", max_lines=3)


def test_long_reference_rejected_long_description_truncated() -> None:
    text = f"date,amount,ref,memo\n2026-12-01,1.00,{'r' * 201},x\n"
    with pytest.raises(StatementError):
        parse_statement(text, "USD")
    lines = parse_statement(f"date,amount,memo\n2026-12-01,1.00,{'m' * 900}\n", "USD")
    assert len(lines[0].description) == 500


def test_currency_exponents() -> None:
    assert minor_unit_exponent("USD") == 2
    assert minor_unit_exponent("JPY") == 0
    assert minor_unit_exponent("KWD") == 3
