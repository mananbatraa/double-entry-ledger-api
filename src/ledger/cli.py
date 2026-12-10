"""``ledger`` command: serve the API, run migrations, verify integrity, purge old keys,
run the webhook delivery worker, reconcile a statement CSV."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from ledger.config import get_settings
from ledger.db import Database

if TYPE_CHECKING:
    from alembic.config import Config
    from sqlalchemy.orm import Session


def _alembic_config() -> Config:
    from alembic.config import Config

    # Source checkout first, then the working directory (the container copies the
    # migrations next to the app), overridable with LEDGER_MIGRATIONS_ROOT.
    candidates = [Path(__file__).resolve().parents[2], Path.cwd()]
    if env := os.environ.get("LEDGER_MIGRATIONS_ROOT"):
        candidates.insert(0, Path(env))
    root = next((c for c in candidates if (c / "migrations").is_dir()), candidates[-1])
    ini = root / "alembic.ini"
    cfg = Config(str(ini)) if ini.exists() else Config()
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", get_settings().database_url)
    return cfg


def cmd_migrate(args: argparse.Namespace) -> int:
    from alembic import command

    command.upgrade(_alembic_config(), args.revision)
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    import tempfile

    import uvicorn

    from ledger.metrics import MULTIPROC_ENV, prepare_multiprocess_dir

    if args.workers > 1:
        # Each worker process keeps its own counters; they meet in files in this
        # directory, which /metrics merges (see ledger.metrics).
        prepare_multiprocess_dir(
            os.environ.get(MULTIPROC_ENV) or tempfile.mkdtemp(prefix="ledger-metrics-")
        )
    uvicorn.run(
        "ledger.api.app:create_app",
        factory=True,
        host=args.host,
        port=args.port,
        workers=args.workers,
    )
    return 0


def cmd_verify(_: argparse.Namespace) -> int:
    from ledger.services.ledger import trial_balance, verify_integrity

    db = Database(get_settings())
    try:
        with db.session() as s:
            report = verify_integrity(s)
            lines = trial_balance(s)
    finally:
        db.dispose()
    out = {
        "ok": report.ok and all(line.balanced for line in lines),
        "accounts_checked": report.accounts_checked,
        "drifted_accounts": report.drifted_accounts,
        "unbalanced_entries": report.unbalanced_entries,
        "trial_balance": [
            {"currency": x.currency, "debits": x.debit_total, "credits": x.credit_total}
            for x in lines
        ],
    }
    print(json.dumps(out, indent=2))
    return 0 if out["ok"] else 1


def cmd_purge(args: argparse.Namespace) -> int:
    from ledger.idempotency import purge_expired

    settings = get_settings()
    hours = args.hours or settings.idempotency_ttl_hours
    db = Database(settings)
    try:
        n = db.transact(lambda s: purge_expired(s, older_than=dt.timedelta(hours=hours)))
    finally:
        db.dispose()
    print(f"purged {n} idempotency key(s) older than {hours}h")
    return 0


def cmd_webhooks_worker(args: argparse.Namespace) -> int:
    import logging
    import signal
    import threading

    from ledger.webhooks.worker import Worker, make_client

    settings = get_settings()
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # the worker logs each attempt itself
    db = Database(settings)
    if settings.webhook_worker_metrics_port and not args.once:
        from prometheus_client import start_http_server

        start_http_server(settings.webhook_worker_metrics_port)
        logging.info("worker metrics on :%d/metrics", settings.webhook_worker_metrics_port)
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    with make_client(settings) as client:
        worker = Worker(db, settings, client)
        try:
            if args.once:
                print(f"processed {len(worker.run_once())} delivery attempt(s)")
            else:
                worker.run_forever(stop)
        finally:
            worker.close()
            db.dispose()
    return 0


def cmd_reconcile(args: argparse.Namespace) -> int:

    from ledger.api.schemas import ReconciliationItemOut, ReconciliationOut
    from ledger.domain import ReconciliationItemKind, ReconciliationStatus
    from ledger.reconciliation import service as rec
    from ledger.services.ledger import get_account_by_code

    settings = get_settings()
    content = Path(args.statement).read_bytes()
    db = Database(settings)
    try:

        def tx(s: Session) -> tuple[dict[str, object], list[dict[str, object]]]:
            account = get_account_by_code(s, args.account)
            run = rec.reconcile_csv(
                s,
                account.id,
                content,
                statement_filename=Path(args.statement).name,
                window_days=(
                    settings.reconciliation_window_days if args.window is None else args.window
                ),
                period_start=args.period_start,
                period_end=args.period_end,
                statement_opening_balance=args.opening_balance,
                statement_closing_balance=args.closing_balance,
                max_lines=settings.reconciliation_max_lines,
            )
            exceptions = [
                ReconciliationItemOut.of(i).model_dump(mode="json")
                for i in rec.list_items(
                    s,
                    run.id,
                    limit=args.show,
                    kinds=[k for k in ReconciliationItemKind if k.value != "matched"],
                )
            ]
            return ReconciliationOut.of(run).model_dump(mode="json"), exceptions

        summary, exceptions = db.transact(tx)
    finally:
        db.dispose()
    print(json.dumps({**summary, "exceptions": exceptions}, indent=2))
    return 0 if summary["status"] == ReconciliationStatus.RECONCILED.value else 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ledger", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("serve", help="run the HTTP API")
    p.add_argument("--host", default="0.0.0.0")  # noqa: S104 - container default
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--workers", type=int, default=1)
    p.set_defaults(fn=cmd_serve)

    p = sub.add_parser("migrate", help="apply database migrations")
    p.add_argument("revision", nargs="?", default="head")
    p.set_defaults(fn=cmd_migrate)

    p = sub.add_parser("verify", help="recompute balances and check every entry balances")
    p.set_defaults(fn=cmd_verify)

    p = sub.add_parser("purge-idempotency-keys", help="delete expired idempotency keys")
    p.add_argument("--hours", type=int, default=None)
    p.set_defaults(fn=cmd_purge)

    p = sub.add_parser("webhooks-worker", help="send queued webhook deliveries")
    p.add_argument("--once", action="store_true", help="process one batch and exit")
    p.set_defaults(fn=cmd_webhooks_worker)

    p = sub.add_parser(
        "reconcile",
        help="match a statement CSV against an account; exit 0 if reconciled, 2 if not",
    )
    p.add_argument("statement", help="path to the statement CSV")
    p.add_argument("--account", required=True, help="account code, e.g. assets:bank:operating")
    p.add_argument("--window", type=int, default=None, help="date tolerance in days")
    p.add_argument("--period-start", type=dt.date.fromisoformat, default=None)
    p.add_argument("--period-end", type=dt.date.fromisoformat, default=None)
    p.add_argument("--opening-balance", type=int, default=None, help="minor units")
    p.add_argument("--closing-balance", type=int, default=None, help="minor units")
    p.add_argument("--show", type=int, default=50, help="exceptions to print (default 50)")
    p.set_defaults(fn=cmd_reconcile)

    args = parser.parse_args(argv)
    code: int = args.fn(args)
    return code


if __name__ == "__main__":
    sys.exit(main())
