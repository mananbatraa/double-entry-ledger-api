"""JSON representations of ledger objects inside webhook events.

They match the HTTP API's response bodies (a test pins that), so a consumer can use the
same parser for ``GET /v1/entries/{id}`` and for an ``entry.posted`` event.
"""

from __future__ import annotations

from typing import Any

from ledger.models import Account, Hold, JournalEntry, ReconciliationRun, WebhookEvent


def account_payload(a: Account) -> dict[str, Any]:
    return {
        "id": str(a.id),
        "code": a.code,
        "name": a.name,
        "type": a.type.value,
        "normal_balance": a.normal_balance.value,
        "currency": a.currency,
        "allow_negative": a.allow_negative,
        "balance": a.balance,
        "debit_total": a.debit_total,
        "credit_total": a.credit_total,
        "held": a.held_total,
        "available": a.available,
        "version": a.version,
        "metadata": a.metadata_,
        "created_at": a.created_at.isoformat().replace("+00:00", "Z"),
    }


def entry_payload(e: JournalEntry) -> dict[str, Any]:
    return {
        "id": str(e.id),
        "seq": e.seq,
        "description": e.description,
        "external_ref": e.external_ref,
        "effective_date": e.effective_date.isoformat(),
        "reverses_entry_id": str(e.reverses_entry_id) if e.reverses_entry_id else None,
        "metadata": e.metadata_,
        "created_at": e.created_at.isoformat().replace("+00:00", "Z"),
        "postings": [
            {
                "id": str(p.id),
                "seq": p.seq,
                "entry_id": str(p.entry_id),
                "account_id": str(p.account_id),
                "direction": p.direction.value,
                "amount": p.amount,
                "currency": p.currency,
                "created_at": p.created_at.isoformat().replace("+00:00", "Z"),
            }
            for p in e.postings
        ],
    }


def hold_payload(h: Hold) -> dict[str, Any]:
    return {
        "id": str(h.id),
        "seq": h.seq,
        "source_account_id": str(h.source_account_id),
        "destination_account_id": str(h.destination_account_id),
        "amount": h.amount,
        "currency": h.currency,
        "status": h.status.value,
        "captured_amount": h.captured_amount,
        "entry_id": str(h.entry_id) if h.entry_id else None,
        "description": h.description,
        "external_ref": h.external_ref,
        "metadata": h.metadata_,
        "expires_at": h.expires_at.isoformat().replace("+00:00", "Z"),
        "resolved_at": h.resolved_at.isoformat().replace("+00:00", "Z") if h.resolved_at else None,
        "created_at": h.created_at.isoformat().replace("+00:00", "Z"),
    }


def reconciliation_payload(r: ReconciliationRun) -> dict[str, Any]:
    return {
        "id": str(r.id),
        "seq": r.seq,
        "account_id": str(r.account_id),
        "currency": r.currency,
        "status": r.status.value,
        "statement_sha256": r.statement_sha256,
        "statement_filename": r.statement_filename,
        "period_start": r.period_start.isoformat(),
        "period_end": r.period_end.isoformat(),
        "date_window_days": r.date_window_days,
        "statement_lines": r.statement_lines,
        "matched": r.matched,
        "amount_mismatches": r.amount_mismatches,
        "statement_only": r.statement_only,
        "ledger_only": r.ledger_only,
        "statement_total": r.statement_total,
        "ledger_total": r.ledger_total,
        "ledger_opening_balance": r.ledger_opening_balance,
        "ledger_closing_balance": r.ledger_closing_balance,
        "adjusted_opening_balance": r.adjusted_opening_balance,
        "adjusted_closing_balance": r.adjusted_closing_balance,
        "statement_opening_balance": r.statement_opening_balance,
        "statement_closing_balance": r.statement_closing_balance,
        "closing_difference": (
            None
            if r.statement_closing_balance is None
            else r.statement_closing_balance - r.adjusted_closing_balance
        ),
        "created_at": r.created_at.isoformat().replace("+00:00", "Z"),
    }


def envelope(event: WebhookEvent) -> dict[str, Any]:
    """The body POSTed to endpoints: identical bytes on every attempt of an event."""
    return {
        "id": str(event.id),
        "seq": event.seq,
        "type": event.type,
        "created_at": event.created_at.isoformat().replace("+00:00", "Z"),
        "data": event.payload,
    }
