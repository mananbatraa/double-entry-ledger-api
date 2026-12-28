"""HTTP routes. Handlers are thin: parse, call a service inside a transaction, serialize."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from ledger.api.deps import (
    DB,
    CurrentPrincipal,
    IdempotencyKey,
    decode_cursor,
    encode_cursor,
    requires,
    run_idempotent,
)
from ledger.api.schemas import (
    AccountCreate,
    AccountOut,
    BalanceOut,
    EntryCreate,
    EntryOut,
    IntegrityOut,
    Page,
    PostingOut,
    Problem,
    ReversalCreate,
    TransferCreate,
    TrialBalanceLineOut,
    TrialBalanceOut,
)
from ledger.domain import PostingSpec
from ledger.services import ledger as svc

ERRORS: dict[int | str, dict[str, Any]] = {
    code: {"model": Problem} for code in (400, 404, 409, 422)
}
Limit = Annotated[int, Query(ge=1, le=1000, description="Page size (capped by server config)")]

router = APIRouter(prefix="/v1", responses=ERRORS)
health = APIRouter(tags=["health"])


def _limit(request: Request, limit: int) -> int:
    cap: int = request.app.state.settings.max_page_size
    return min(limit, cap)


# --------------------------------------------------------------------------- health


@health.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@health.get("/readyz")
def readyz(db: DB) -> dict[str, str]:
    with db.session() as s:
        s.execute(text("SELECT 1"))
    return {"status": "ready"}


# --------------------------------------------------------------------------- accounts


@router.post(
    "/accounts",
    status_code=201,
    response_model=AccountOut,
    tags=["accounts"],
    dependencies=[requires("ledger:write")],
)
def create_account(
    body: AccountCreate, db: DB, principal: CurrentPrincipal, key: IdempotencyKey = None
) -> JSONResponse:
    def op(s: Session) -> tuple[int, dict[str, Any]]:
        a = svc.create_account(
            s,
            code=body.code,
            name=body.name,
            type=body.type,
            currency=body.currency,
            allow_negative=body.allow_negative,
            metadata=body.metadata,
        )
        s.flush()
        s.refresh(a)
        return 201, AccountOut.of(a).model_dump(mode="json")

    return run_idempotent(
        db,
        scope="POST /v1/accounts",
        key=key,
        body=body,
        operation=op,
        principal=principal,
        require_key=False,
    )


@router.get(
    "/accounts",
    response_model=Page[AccountOut],
    tags=["accounts"],
    dependencies=[requires("ledger:read")],
)
def list_accounts(
    request: Request,
    db: DB,
    limit: Limit = 50,
    cursor: str | None = None,
    currency: str | None = None,
) -> Page[AccountOut]:
    n = _limit(request, limit)
    with db.session() as s:
        rows = svc.list_accounts(
            s, limit=n + 1, after_code=decode_cursor(cursor, str), currency=currency
        )
    more = len(rows) > n
    rows = rows[:n]
    return Page[AccountOut](
        data=[AccountOut.of(a) for a in rows],
        next_cursor=encode_cursor(rows[-1].code) if more else None,
    )


@router.get(
    "/accounts/by-code/{code:path}",
    response_model=AccountOut,
    tags=["accounts"],
    dependencies=[requires("ledger:read")],
)
def get_account_by_code(code: str, db: DB) -> AccountOut:
    with db.session() as s:
        return AccountOut.of(svc.get_account_by_code(s, code))


@router.get(
    "/accounts/{account_id}",
    response_model=AccountOut,
    tags=["accounts"],
    dependencies=[requires("ledger:read")],
)
def get_account(account_id: uuid.UUID, db: DB) -> AccountOut:
    with db.session() as s:
        return AccountOut.of(svc.get_account(s, account_id))


@router.get(
    "/accounts/{account_id}/balance",
    response_model=BalanceOut,
    tags=["accounts"],
    dependencies=[requires("ledger:read")],
)
def get_balance(
    account_id: uuid.UUID,
    db: DB,
    as_of: Annotated[
        dt.date | None, Query(description="Balance at end of this effective date")
    ] = None,
) -> BalanceOut:
    with db.session() as s:
        if as_of is None:
            return BalanceOut.current(svc.get_account(s, account_id))
        return BalanceOut.historical(svc.balance_as_of(s, account_id, as_of))


@router.get(
    "/accounts/{account_id}/postings",
    response_model=Page[PostingOut],
    tags=["accounts"],
    dependencies=[requires("ledger:read")],
)
def list_account_postings(
    request: Request,
    account_id: uuid.UUID,
    db: DB,
    limit: Limit = 50,
    cursor: str | None = None,
) -> Page[PostingOut]:
    n = _limit(request, limit)
    with db.session() as s:
        rows = svc.list_postings(s, account_id, limit=n + 1, after_seq=decode_cursor(cursor, int))
    more = len(rows) > n
    rows = rows[:n]
    return Page[PostingOut](
        data=[PostingOut.of(p) for p in rows],
        next_cursor=encode_cursor(rows[-1].seq) if more else None,
    )


# --------------------------------------------------------------------------- entries


def _entry_response(entry: Any) -> tuple[int, dict[str, Any]]:
    return 201, EntryOut.of(entry).model_dump(mode="json")


@router.post(
    "/entries",
    status_code=201,
    response_model=EntryOut,
    tags=["entries"],
    dependencies=[requires("ledger:write")],
)
def create_entry(
    body: EntryCreate, db: DB, principal: CurrentPrincipal, key: IdempotencyKey = None
) -> JSONResponse:
    specs = [PostingSpec(p.account_id, p.direction, p.amount, p.currency) for p in body.postings]

    def op(s: Session) -> tuple[int, dict[str, Any]]:
        return _entry_response(
            svc.post_entry(
                s,
                postings=specs,
                description=body.description,
                external_ref=body.external_ref,
                effective_date=body.effective_date,
                metadata=body.metadata,
            )
        )

    return run_idempotent(
        db, scope="POST /v1/entries", key=key, body=body, operation=op, principal=principal
    )


@router.post(
    "/transfers",
    status_code=201,
    response_model=EntryOut,
    tags=["entries"],
    dependencies=[requires("ledger:write")],
)
def create_transfer(
    body: TransferCreate, db: DB, principal: CurrentPrincipal, key: IdempotencyKey = None
) -> JSONResponse:
    def op(s: Session) -> tuple[int, dict[str, Any]]:
        return _entry_response(
            svc.transfer(
                s,
                source_id=body.source_account_id,
                destination_id=body.destination_account_id,
                amount=body.amount,
                description=body.description,
                external_ref=body.external_ref,
                effective_date=body.effective_date,
                metadata=body.metadata,
            )
        )

    return run_idempotent(
        db, scope="POST /v1/transfers", key=key, body=body, operation=op, principal=principal
    )


@router.get(
    "/entries",
    response_model=Page[EntryOut],
    tags=["entries"],
    dependencies=[requires("ledger:read")],
)
def list_entries(
    request: Request,
    db: DB,
    limit: Limit = 50,
    cursor: str | None = None,
    account_id: uuid.UUID | None = None,
    external_ref: str | None = None,
) -> Page[EntryOut]:
    n = _limit(request, limit)
    with db.session() as s:
        rows = svc.list_entries(
            s,
            limit=n + 1,
            after_seq=decode_cursor(cursor, int),
            account_id=account_id,
            external_ref=external_ref,
        )
        more = len(rows) > n
        rows = rows[:n]
        data = [EntryOut.of(e) for e in rows]
    return Page[EntryOut](data=data, next_cursor=encode_cursor(rows[-1].seq) if more else None)


@router.get(
    "/entries/{entry_id}",
    response_model=EntryOut,
    tags=["entries"],
    dependencies=[requires("ledger:read")],
)
def get_entry(entry_id: uuid.UUID, db: DB) -> EntryOut:
    with db.session() as s:
        return EntryOut.of(svc.get_entry(s, entry_id))


@router.post(
    "/entries/{entry_id}/reverse",
    status_code=201,
    response_model=EntryOut,
    tags=["entries"],
    dependencies=[requires("ledger:write")],
)
def reverse_entry(
    entry_id: uuid.UUID,
    db: DB,
    principal: CurrentPrincipal,
    body: ReversalCreate | None = None,
    key: IdempotencyKey = None,
) -> JSONResponse:
    req = body or ReversalCreate.model_validate({})

    def op(s: Session) -> tuple[int, dict[str, Any]]:
        return _entry_response(
            svc.reverse_entry(
                s,
                entry_id,
                description=req.description,
                effective_date=req.effective_date,
                metadata=req.metadata,
            )
        )

    return run_idempotent(
        db,
        scope=f"POST /v1/entries/{entry_id}/reverse",
        key=key,
        body=req,
        operation=op,
        principal=principal,
    )


# --------------------------------------------------------------------------- reports


@router.get(
    "/reports/trial-balance",
    response_model=TrialBalanceOut,
    tags=["reports"],
    dependencies=[requires("ledger:read")],
)
def get_trial_balance(db: DB) -> TrialBalanceOut:
    with db.session() as s:
        lines = svc.trial_balance(s)
    return TrialBalanceOut(
        balanced=all(line.balanced for line in lines),
        currencies=[TrialBalanceLineOut.of(line) for line in lines],
    )


@router.get(
    "/reports/integrity",
    response_model=IntegrityOut,
    tags=["reports"],
    dependencies=[requires("ledger:read")],
)
def get_integrity(db: DB) -> IntegrityOut:
    with db.session() as s, s.begin():
        s.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        r = svc.verify_integrity(s)
    return IntegrityOut(
        ok=r.ok,
        accounts_checked=r.accounts_checked,
        drifted_accounts=r.drifted_accounts,
        unbalanced_entries=r.unbalanced_entries,
        drifted_holds=r.drifted_holds,
    )
