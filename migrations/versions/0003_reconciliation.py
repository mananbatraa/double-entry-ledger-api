"""Statement reconciliation: runs and their line items, both append-only.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-09
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

run_status = pg.ENUM("reconciled", "exceptions", name="reconciliation_status", create_type=False)
item_kind = pg.ENUM(
    "matched",
    "amount_mismatch",
    "statement_only",
    "ledger_only",
    name="reconciliation_item_kind",
    create_type=False,
)
match_method = pg.ENUM("reference", "amount_date", name="match_method", create_type=False)

GUARDS = """
-- A reconciliation is an audit record: what was compared, when, and what was found.
CREATE TRIGGER reconciliation_runs_immutable BEFORE UPDATE OR DELETE ON reconciliation_runs
    FOR EACH ROW EXECUTE FUNCTION ledger_forbid_mutation();
CREATE TRIGGER reconciliation_items_immutable BEFORE UPDATE OR DELETE ON reconciliation_items
    FOR EACH ROW EXECUTE FUNCTION ledger_forbid_mutation();
"""


def upgrade() -> None:
    bind = op.get_bind()
    for enum in (run_status, item_kind, match_method):
        enum.create(bind, checkfirst=True)

    op.create_table(
        "reconciliation_runs",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("seq", sa.BigInteger, sa.Identity(always=True), nullable=False, unique=True),
        sa.Column(
            "account_id", pg.UUID(as_uuid=True), sa.ForeignKey("accounts.id"), nullable=False
        ),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("status", run_status, nullable=False),
        sa.Column("statement_sha256", sa.String(64), nullable=False),
        sa.Column("statement_filename", sa.String(255)),
        sa.Column("period_start", sa.Date, nullable=False),
        sa.Column("period_end", sa.Date, nullable=False),
        sa.Column("date_window_days", sa.Integer, nullable=False),
        sa.Column("statement_lines", sa.Integer, nullable=False),
        sa.Column("matched", sa.Integer, nullable=False),
        sa.Column("amount_mismatches", sa.Integer, nullable=False),
        sa.Column("statement_only", sa.Integer, nullable=False),
        sa.Column("ledger_only", sa.Integer, nullable=False),
        sa.Column("statement_total", sa.BigInteger, nullable=False),
        sa.Column("ledger_total", sa.BigInteger, nullable=False),
        sa.Column("ledger_opening_balance", sa.BigInteger, nullable=False),
        sa.Column("ledger_closing_balance", sa.BigInteger, nullable=False),
        sa.Column("adjusted_opening_balance", sa.BigInteger, nullable=False),
        sa.Column("adjusted_closing_balance", sa.BigInteger, nullable=False),
        sa.Column("statement_opening_balance", sa.BigInteger),
        sa.Column("statement_closing_balance", sa.BigInteger),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint("period_start <= period_end", name="ck_reconciliation_runs_period"),
        sa.CheckConstraint("date_window_days >= 0", name="ck_reconciliation_runs_window"),
    )
    op.create_index(
        "ix_reconciliation_runs_account_seq", "reconciliation_runs", ["account_id", "seq"]
    )

    op.create_table(
        "reconciliation_items",
        sa.Column("id", sa.BigInteger, sa.Identity(always=True), primary_key=True),
        sa.Column(
            "run_id", pg.UUID(as_uuid=True), sa.ForeignKey("reconciliation_runs.id"), nullable=False
        ),
        sa.Column("position", sa.Integer, nullable=False),
        sa.Column("kind", item_kind, nullable=False),
        sa.Column("method", match_method),
        sa.Column("statement_line", sa.Integer),
        sa.Column("statement_date", sa.Date),
        sa.Column("statement_amount", sa.BigInteger),
        sa.Column("statement_reference", sa.String(200)),
        sa.Column("statement_description", sa.String(500)),
        sa.Column("statement_transaction_id", sa.String(200)),
        sa.Column("entry_id", pg.UUID(as_uuid=True), sa.ForeignKey("journal_entries.id")),
        sa.Column("ledger_date", sa.Date),
        sa.Column("ledger_amount", sa.BigInteger),
        sa.Column("ledger_reference", sa.String(200)),
        sa.UniqueConstraint("run_id", "position", name="uq_reconciliation_items_run_position"),
        sa.CheckConstraint(
            "CASE kind "
            "WHEN 'statement_only' THEN statement_line IS NOT NULL AND entry_id IS NULL "
            "WHEN 'ledger_only' THEN statement_line IS NULL AND entry_id IS NOT NULL "
            "ELSE statement_line IS NOT NULL AND entry_id IS NOT NULL AND method IS NOT NULL "
            "END",
            name="ck_reconciliation_items_shape",
        ),
    )
    op.create_index(
        "ix_reconciliation_items_run_kind", "reconciliation_items", ["run_id", "kind", "position"]
    )
    op.execute(GUARDS)


def downgrade() -> None:
    op.drop_table("reconciliation_items")
    op.drop_table("reconciliation_runs")
    bind = op.get_bind()
    for enum in (match_method, item_kind, run_status):
        enum.drop(bind, checkfirst=True)
