"""Reconciliation routes: upload a statement CSV for an account, read runs and items."""

from __future__ import annotations

import csv
import datetime as dt
import io
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, File, Form, Query, Request, UploadFile
from fastapi.responses import JSONResponse, Response
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ledger.api.deps import (
    DB,
    CurrentPrincipal,
    IdempotencyKey,
    decode_cursor,
    encode_cursor,
    requires,
    run_idempotent,
)
from ledger.api.routes import ERRORS, Limit, _limit
from ledger.api.schemas import (
    Page,
    ReconciliationItemOut,
    ReconciliationOut,
    ReconciliationRequest,
)
from ledger.config import Settings
from ledger.domain import ReconciliationItemKind
from ledger.errors import ValidationFailed
from ledger.reconciliation import service as rec

router = APIRouter(prefix="/v1", responses=ERRORS, tags=["reconciliation"])

REPORT_COLUMNS = (
    "position",
    "kind",
    "method",
    "statement_line",
    "statement_date",
    "statement_amount",
    "statement_reference",
    "statement_description",
    "statement_transaction_id",
    "entry_id",
    "ledger_date",
    "ledger_amount",
    "ledger_reference",
    "difference",
)


def _settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


async def _read_limited(upload: UploadFile, limit: int) -> bytes:
    content = await upload.read(limit + 1)
    if len(content) > limit:
        raise ValidationFailed(f"statement is larger than {limit} bytes", max_bytes=limit)
    if not content.strip():
        raise ValidationFailed("statement file is empty")
    return content


@router.post(
    "/accounts/{account_id}/reconciliations",
    status_code=201,
    response_model=ReconciliationOut,
    dependencies=[requires("reconciliation:write")],
)
async def create_reconciliation(
    request: Request,
    account_id: uuid.UUID,
    db: DB,
    principal: CurrentPrincipal,
    statement: Annotated[UploadFile, File(description="Statement CSV (UTF-8, header row)")],
    date_window_days: Annotated[int | None, Form(ge=0, le=rec.MAX_WINDOW_DAYS)] = None,
    period_start: Annotated[dt.date | None, Form()] = None,
    period_end: Annotated[dt.date | None, Form()] = None,
    opening_balance: Annotated[
        int | None, Form(description="Opening balance printed on the statement (minor units)")
    ] = None,
    closing_balance: Annotated[
        int | None, Form(description="Closing balance printed on the statement (minor units)")
    ] = None,
    key: IdempotencyKey = None,
) -> JSONResponse:
    """Match a statement against the account's ledger and record the result.

    The run is stored even when it finds exceptions (that is the point): ``status`` says
    whether everything matched and the stated balances agree. A ``reconciliation.completed``
    webhook is emitted in the same transaction.
    """
    settings = _settings(request)
    content = await _read_limited(statement, settings.reconciliation_max_bytes)
    window = settings.reconciliation_window_days if date_window_days is None else date_window_days
    body = ReconciliationRequest(
        account_id=account_id,
        statement_sha256=rec.statement_digest(content),
        statement_filename=statement.filename,
        date_window_days=window,
        period_start=period_start,
        period_end=period_end,
        opening_balance=opening_balance,
        closing_balance=closing_balance,
    )

    def op(s: Session) -> tuple[int, dict[str, Any]]:
        run = rec.reconcile_csv(
            s,
            account_id,
            content,
            statement_filename=(statement.filename or None) and statement.filename[:255],
            window_days=window,
            period_start=period_start,
            period_end=period_end,
            statement_opening_balance=opening_balance,
            statement_closing_balance=closing_balance,
            max_lines=settings.reconciliation_max_lines,
        )
        return 201, ReconciliationOut.of(run).model_dump(mode="json")

    # Database work and matching are blocking: keep them off the event loop.
    return await run_in_threadpool(
        run_idempotent,
        db,
        scope=f"POST /v1/accounts/{account_id}/reconciliations",
        key=key,
        body=body,
        operation=op,
        principal=principal,
        require_key=False,
    )


@router.get(
    "/accounts/{account_id}/reconciliations",
    response_model=Page[ReconciliationOut],
    dependencies=[requires("reconciliation:read")],
)
def list_reconciliations(
    request: Request, account_id: uuid.UUID, db: DB, limit: Limit = 50, cursor: str | None = None
) -> Page[ReconciliationOut]:
    """The account's runs, newest first."""
    n = _limit(request, limit)
    with db.session() as s:
        rows = rec.list_runs(s, account_id, limit=n + 1, before_seq=decode_cursor(cursor, int))
    more = len(rows) > n
    rows = rows[:n]
    return Page[ReconciliationOut](
        data=[ReconciliationOut.of(r) for r in rows],
        next_cursor=encode_cursor(rows[-1].seq) if more else None,
    )


@router.get(
    "/reconciliations/{run_id}",
    response_model=ReconciliationOut,
    dependencies=[requires("reconciliation:read")],
)
def get_reconciliation(run_id: uuid.UUID, db: DB) -> ReconciliationOut:
    with db.session() as s:
        return ReconciliationOut.of(rec.get_run(s, run_id))


@router.get(
    "/reconciliations/{run_id}/items",
    response_model=Page[ReconciliationItemOut],
    dependencies=[requires("reconciliation:read")],
)
def list_reconciliation_items(
    request: Request,
    run_id: uuid.UUID,
    db: DB,
    limit: Limit = 50,
    cursor: str | None = None,
    kind: Annotated[
        list[ReconciliationItemKind] | None,
        Query(description="Only these kinds (repeatable); e.g. everything but matched"),
    ] = None,
) -> Page[ReconciliationItemOut]:
    n = _limit(request, limit)
    with db.session() as s:
        rows = rec.list_items(
            s, run_id, limit=n + 1, after_position=decode_cursor(cursor, int), kinds=kind
        )
    more = len(rows) > n
    rows = rows[:n]
    return Page[ReconciliationItemOut](
        data=[ReconciliationItemOut.of(i) for i in rows],
        next_cursor=encode_cursor(rows[-1].position) if more else None,
    )


@router.get(
    "/reconciliations/{run_id}/report.csv",
    response_class=Response,
    responses={200: {"content": {"text/csv": {}}}},
    dependencies=[requires("reconciliation:read")],
)
def reconciliation_report(
    run_id: uuid.UUID,
    db: DB,
    exceptions_only: Annotated[bool, Query(description="Leave out matched items")] = False,
) -> Response:
    """Every item of a run as CSV, for a spreadsheet or the finance team."""
    kinds = [k for k in ReconciliationItemKind if k is not ReconciliationItemKind.MATCHED]
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(REPORT_COLUMNS)
    with db.session() as s:
        after: int | None = None
        while True:
            batch = rec.list_items(
                s,
                run_id,
                limit=1000,
                after_position=after,
                kinds=kinds if exceptions_only else None,
            )
            for i in batch:
                writer.writerow(
                    [
                        "" if (v := getattr(i, col)) is None else getattr(v, "value", v)
                        for col in REPORT_COLUMNS
                    ]
                )
            if len(batch) < 1000:
                break
            after = batch[-1].position
    return Response(
        out.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="reconciliation-{run_id}.csv"'},
    )
