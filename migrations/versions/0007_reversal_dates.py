"""A reversal never takes effect before the entry it undoes.

Revision ID: 0007
Revises: 0006
Create Date: 2027-01-02
"""

from __future__ import annotations

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

# A trigger, not a CHECK: the rule compares two rows. Journal rows are append-only, so
# checking on INSERT is enough, and rows written before this migration are left alone.
GUARDS = """
CREATE FUNCTION ledger_check_reversal_date() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    original_date date;
BEGIN
    SELECT effective_date INTO original_date
      FROM journal_entries WHERE id = NEW.reverses_entry_id;
    IF NEW.effective_date < original_date THEN
        RAISE EXCEPTION 'reversal dated % is before journal entry % dated %',
            NEW.effective_date, NEW.reverses_entry_id, original_date
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER journal_entries_reversal_date BEFORE INSERT ON journal_entries
    FOR EACH ROW WHEN (NEW.reverses_entry_id IS NOT NULL)
    EXECUTE FUNCTION ledger_check_reversal_date();
"""


def upgrade() -> None:
    op.execute(GUARDS)


def downgrade() -> None:
    op.execute("DROP TRIGGER journal_entries_reversal_date ON journal_entries")
    op.execute("DROP FUNCTION ledger_check_reversal_date()")
