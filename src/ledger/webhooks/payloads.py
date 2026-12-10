"""JSON representations of ledger objects inside webhook events.

They match the HTTP API's response bodies (a test pins that), so a consumer can use the
same parser for ``GET /v1/entries/{id}`` and for an ``entry.posted`` event.
"""

from __future__ import annotations

from typing import Any

from ledger.models import Account, JournalEntry, WebhookEvent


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


def envelope(event: WebhookEvent) -> dict[str, Any]:
    """The body POSTed to endpoints: identical bytes on every attempt of an event."""
    return {
        "id": str(event.id),
        "seq": event.seq,
        "type": event.type,
        "created_at": event.created_at.isoformat().replace("+00:00", "Z"),
        "data": event.payload,
    }
