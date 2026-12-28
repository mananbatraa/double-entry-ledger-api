"""Authorization holds: reserve funds now, capture, void or expire them later.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-28
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

hold_status = pg.ENUM(
    "pending", "captured", "voided", "expired", name="hold_status", create_type=False
)

BALANCE = (
    "CASE WHEN normal_balance = 'debit' "
    "THEN debit_total - credit_total ELSE credit_total - debit_total END"
)

GUARDS = """
-- A hold is resolved exactly once, and its terms never change.
CREATE FUNCTION ledger_guard_hold() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'holds cannot be deleted'
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    IF OLD.status <> 'pending' THEN
        RAISE EXCEPTION 'hold % is already %', OLD.id, OLD.status
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    IF (to_jsonb(NEW) - ARRAY['status', 'captured_amount', 'entry_id', 'resolved_at'])
       IS DISTINCT FROM
       (to_jsonb(OLD) - ARRAY['status', 'captured_amount', 'entry_id', 'resolved_at']) THEN
        RAISE EXCEPTION 'the terms of hold % are immutable', OLD.id
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER holds_guard BEFORE UPDATE OR DELETE ON holds
    FOR EACH ROW EXECUTE FUNCTION ledger_guard_hold();
"""


def upgrade() -> None:
    hold_status.create(op.get_bind(), checkfirst=True)
    op.add_column(
        "accounts", sa.Column("held_total", sa.BigInteger, nullable=False, server_default="0")
    )
    op.create_check_constraint("ck_accounts_held_total", "accounts", "held_total >= 0")
    # The overdraft rule now protects reserved money too: balance - held >= 0.
    op.drop_constraint("ck_accounts_no_overdraft", "accounts", type_="check")
    op.create_check_constraint(
        "ck_accounts_no_overdraft", "accounts", f"allow_negative OR {BALANCE} >= held_total"
    )

    op.create_table(
        "holds",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("seq", sa.BigInteger, sa.Identity(always=True), nullable=False, unique=True),
        sa.Column("source_account_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("destination_account_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("amount", sa.BigInteger, nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("status", hold_status, nullable=False, server_default="pending"),
        sa.Column("captured_amount", sa.BigInteger),
        sa.Column(
            "entry_id", pg.UUID(as_uuid=True), sa.ForeignKey("journal_entries.id"), unique=True
        ),
        sa.Column("description", sa.Text, nullable=False, server_default=""),
        sa.Column("external_ref", sa.String(200)),
        sa.Column("metadata", pg.JSONB, nullable=False, server_default="{}"),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.ForeignKeyConstraint(
            ["source_account_id", "currency"],
            ["accounts.id", "accounts.currency"],
            name="fk_holds_source_currency",
        ),
        sa.ForeignKeyConstraint(
            ["destination_account_id", "currency"],
            ["accounts.id", "accounts.currency"],
            name="fk_holds_destination_currency",
        ),
        sa.CheckConstraint("amount > 0", name="ck_holds_amount_positive"),
        sa.CheckConstraint(
            "source_account_id <> destination_account_id", name="ck_holds_distinct_accounts"
        ),
        sa.CheckConstraint(
            "(status = 'pending') = (resolved_at IS NULL) "
            "AND (status = 'captured') = (entry_id IS NOT NULL) "
            "AND (status = 'captured') = (captured_amount IS NOT NULL) "
            "AND (captured_amount IS NULL OR captured_amount BETWEEN 1 AND amount)",
            name="ck_holds_shape",
        ),
    )
    op.create_index("ix_holds_source_seq", "holds", ["source_account_id", "seq"])
    op.create_index("ix_holds_external_ref", "holds", ["external_ref"])
    pending = sa.text("status = 'pending'")
    op.create_index("ix_holds_pending_expiry", "holds", ["expires_at"], postgresql_where=pending)
    op.create_index(
        "ix_holds_source_pending_expiry",
        "holds",
        ["source_account_id", "expires_at"],
        postgresql_where=pending,
    )
    op.execute(GUARDS)


def downgrade() -> None:
    op.drop_table("holds")
    op.execute("DROP FUNCTION ledger_guard_hold()")
    op.drop_constraint("ck_accounts_no_overdraft", "accounts", type_="check")
    op.create_check_constraint(
        "ck_accounts_no_overdraft", "accounts", f"allow_negative OR {BALANCE} >= 0"
    )
    op.drop_constraint("ck_accounts_held_total", "accounts", type_="check")
    op.drop_column("accounts", "held_total")
    hold_status.drop(op.get_bind(), checkfirst=True)
