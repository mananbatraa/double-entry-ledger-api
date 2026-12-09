"""Core ledger: accounts, journal entries, immutable postings, idempotency keys.

Revision ID: 0001
Revises:
Create Date: 2026-12-09
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

account_type = pg.ENUM(
    "asset", "liability", "equity", "revenue", "expense", name="account_type", create_type=False
)
direction = pg.ENUM("debit", "credit", name="direction", create_type=False)

GUARDS = """
-- Journal rows are append-only: corrections are new (reversal) entries, never edits.
CREATE FUNCTION ledger_forbid_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'ledger table % is append-only (% rejected)', TG_TABLE_NAME, TG_OP
        USING ERRCODE = 'integrity_constraint_violation';
END $$;

CREATE TRIGGER journal_entries_immutable BEFORE UPDATE OR DELETE ON journal_entries
    FOR EACH ROW EXECUTE FUNCTION ledger_forbid_mutation();
CREATE TRIGGER postings_immutable BEFORE UPDATE OR DELETE ON postings
    FOR EACH ROW EXECUTE FUNCTION ledger_forbid_mutation();

-- Checked at COMMIT, after all postings of the entry exist: debits = credits per currency.
CREATE FUNCTION ledger_check_entry_balanced() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    bad record;
BEGIN
    SELECT currency,
           sum(CASE WHEN direction = 'debit' THEN amount ELSE -amount END) AS net
      INTO bad
      FROM postings
     WHERE entry_id = NEW.entry_id
     GROUP BY currency
    HAVING sum(CASE WHEN direction = 'debit' THEN amount ELSE -amount END) <> 0
     LIMIT 1;
    IF FOUND THEN
        RAISE EXCEPTION 'journal entry % is unbalanced in % by %', NEW.entry_id, bad.currency, bad.net
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END $$;

CREATE CONSTRAINT TRIGGER postings_balanced AFTER INSERT ON postings
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION ledger_check_entry_balanced();

-- Every entry needs at least two postings (also checked at COMMIT).
CREATE FUNCTION ledger_check_entry_has_postings() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (SELECT count(*) FROM postings WHERE entry_id = NEW.id) < 2 THEN
        RAISE EXCEPTION 'journal entry % has fewer than two postings', NEW.id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END $$;

CREATE CONSTRAINT TRIGGER journal_entries_have_postings AFTER INSERT ON journal_entries
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION ledger_check_entry_has_postings();
"""

DROP_GUARDS = """
DROP TRIGGER IF EXISTS journal_entries_have_postings ON journal_entries;
DROP TRIGGER IF EXISTS postings_balanced ON postings;
DROP TRIGGER IF EXISTS postings_immutable ON postings;
DROP TRIGGER IF EXISTS journal_entries_immutable ON journal_entries;
DROP FUNCTION IF EXISTS ledger_check_entry_has_postings();
DROP FUNCTION IF EXISTS ledger_check_entry_balanced();
DROP FUNCTION IF EXISTS ledger_forbid_mutation();
"""


def upgrade() -> None:
    account_type.create(op.get_bind(), checkfirst=True)
    direction.create(op.get_bind(), checkfirst=True)

    op.create_table(
        "accounts",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("code", sa.String(200), nullable=False, unique=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("type", account_type, nullable=False),
        sa.Column("normal_balance", direction, nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("allow_negative", sa.Boolean, nullable=False),
        sa.Column("debit_total", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("credit_total", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("version", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("metadata", pg.JSONB, nullable=False, server_default="{}"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("id", "currency", name="uq_accounts_id_currency"),
        sa.CheckConstraint("currency ~ '^[A-Z]{3}$'", name="ck_accounts_currency_iso"),
        sa.CheckConstraint("debit_total >= 0 AND credit_total >= 0", name="ck_accounts_totals"),
        sa.CheckConstraint(
            "allow_negative OR CASE WHEN normal_balance = 'debit' "
            "THEN debit_total - credit_total ELSE credit_total - debit_total END >= 0",
            name="ck_accounts_no_overdraft",
        ),
        sa.CheckConstraint(
            "normal_balance = CASE WHEN type IN ('asset', 'expense') "
            "THEN 'debit'::direction ELSE 'credit'::direction END",
            name="ck_accounts_normal_balance",
        ),
    )

    op.create_table(
        "journal_entries",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("seq", sa.BigInteger, sa.Identity(always=True), nullable=False, unique=True),
        sa.Column("description", sa.Text, nullable=False, server_default=""),
        sa.Column("external_ref", sa.String(200)),
        sa.Column("effective_date", sa.Date, nullable=False),
        sa.Column(
            "reverses_entry_id",
            pg.UUID(as_uuid=True),
            sa.ForeignKey("journal_entries.id"),
            unique=True,
        ),
        sa.Column("metadata", pg.JSONB, nullable=False, server_default="{}"),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index("ix_journal_entries_external_ref", "journal_entries", ["external_ref"])
    op.create_index("ix_journal_entries_effective_date", "journal_entries", ["effective_date"])

    op.create_table(
        "postings",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("seq", sa.BigInteger, sa.Identity(always=True), nullable=False, unique=True),
        sa.Column(
            "entry_id", pg.UUID(as_uuid=True), sa.ForeignKey("journal_entries.id"), nullable=False
        ),
        sa.Column("account_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("direction", direction, nullable=False),
        sa.Column("amount", sa.BigInteger, nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.ForeignKeyConstraint(
            ["account_id", "currency"],
            ["accounts.id", "accounts.currency"],
            name="fk_postings_account_currency",
        ),
        sa.CheckConstraint("amount > 0", name="ck_postings_amount_positive"),
    )
    op.create_index("ix_postings_entry_id", "postings", ["entry_id"])
    op.create_index("ix_postings_account_seq", "postings", ["account_id", "seq"])

    op.create_table(
        "idempotency_keys",
        sa.Column("scope", sa.String(200), primary_key=True),
        sa.Column("key", sa.String(255), primary_key=True),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("response_status", sa.Integer, nullable=False),
        sa.Column("response_body", pg.JSONB, nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_index("ix_idempotency_keys_created_at", "idempotency_keys", ["created_at"])

    op.execute(GUARDS)


def downgrade() -> None:
    op.execute(DROP_GUARDS)
    op.drop_table("idempotency_keys")
    op.drop_table("postings")
    op.drop_table("journal_entries")
    op.drop_table("accounts")
    direction.drop(op.get_bind(), checkfirst=True)
    account_type.drop(op.get_bind(), checkfirst=True)
