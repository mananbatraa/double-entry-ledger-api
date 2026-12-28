"""FastAPI application factory and error mapping."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy.exc import DBAPIError, IntegrityError

from ledger import metrics
from ledger.api import holds, keys, reconciliations, webhooks
from ledger.api.deps import document_scopes
from ledger.api.routes import health, router
from ledger.config import Settings, get_settings
from ledger.db import Database, is_retryable, sqlstate
from ledger.errors import LedgerError

log = logging.getLogger(__name__)
PROBLEM = "application/problem+json"


def _problem(status: int, code: str, title: str, detail: str, **extra: Any) -> JSONResponse:
    body: dict[str, Any] = {
        "type": f"https://ledger.example/errors/{code}",
        "title": title,
        "status": status,
        "detail": detail,
    }
    if extra:
        body["extra"] = extra
    return JSONResponse(body, status_code=status, media_type=PROBLEM)


async def _ledger_error(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, LedgerError)
    response = _problem(exc.status_code, exc.code, exc.title, exc.detail, **exc.extra)
    response.headers.update(getattr(exc, "headers", {}))
    return response


async def _integrity_error(_: Request, exc: Exception) -> JSONResponse:
    """Database guards that fired despite the service checks (defense in depth)."""
    assert isinstance(exc, IntegrityError)
    msg = str(exc.orig)
    if "ck_accounts_no_overdraft" in msg:
        return _problem(422, "insufficient_funds", "Account balance would go negative", msg)
    if sqlstate(exc) == "23514":
        return _problem(422, "constraint_violation", "Ledger constraint violated", msg)
    log.warning("integrity error: %s", msg)
    return _problem(409, "conflict", "Conflict", "the request conflicts with existing data")


async def _db_error(_: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, DBAPIError)
    if is_retryable(exc):
        return _problem(
            503, "contention", "Too much contention", "transaction retries exhausted; retry"
        )
    log.error("database error: %s", exc)
    return _problem(500, "database_error", "Database error", "an internal database error occurred")


# Before any app includes the routers: FastAPI builds its route table from these objects.
for _router in (router, holds.router, webhooks.router, reconciliations.router, keys.router):
    document_scopes(_router)


def create_app(settings: Settings | None = None, db: Database | None = None) -> FastAPI:
    settings = settings or get_settings()
    logging.basicConfig(level=settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        owned = db is None
        app.state.db = db or Database(settings)
        try:
            yield
        finally:
            if owned:
                app.state.db.dispose()

    app = FastAPI(
        title="Double-entry ledger API",
        version="0.1.0",
        description=(
            "Balanced journal entries, immutable postings, concurrency-safe balances, "
            "authorization holds, "
            "idempotency keys, signed webhooks and statement reconciliation. "
            "Amounts are integers in minor units. Every /v1 route needs an API key "
            "(`Authorization: Bearer ldgr_...`) holding the scope the route lists."
        ),
        lifespan=lifespan,
    )
    app.state.settings = settings
    if db is not None:
        app.state.db = db
    app.add_exception_handler(LedgerError, _ledger_error)
    app.add_exception_handler(IntegrityError, _integrity_error)
    app.add_exception_handler(DBAPIError, _db_error)
    app.include_router(health)
    app.include_router(router)
    app.include_router(holds.router)
    app.include_router(webhooks.router)
    app.include_router(reconciliations.router)
    app.include_router(keys.router)
    if settings.metrics_enabled:
        app.add_middleware(metrics.HttpMetrics)

        @app.get("/metrics", include_in_schema=False)
        def prometheus_metrics(request: Request) -> Response:
            # Sync handler: the scrape-time queries run in the thread pool.
            body, content_type = metrics.render(request.app.state.db)
            return Response(body, media_type=content_type)

    return app
