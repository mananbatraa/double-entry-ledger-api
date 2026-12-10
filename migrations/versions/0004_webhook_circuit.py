"""Per-endpoint circuit breaker state and the per-endpoint due-queue index.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-10
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "webhook_endpoints",
        sa.Column("consecutive_failures", sa.Integer, nullable=False, server_default="0"),
    )
    op.add_column(
        "webhook_endpoints",
        sa.Column("circuit_open_count", sa.Integer, nullable=False, server_default="0"),
    )
    op.add_column("webhook_endpoints", sa.Column("circuit_open_until", sa.DateTime(timezone=True)))
    op.create_check_constraint(
        "ck_webhook_endpoints_failures",
        "webhook_endpoints",
        "consecutive_failures >= 0 AND circuit_open_count >= 0",
    )
    # The claim query walks each endpoint's due deliveries separately (LATERAL ... LIMIT),
    # so one endpoint's backlog never has to be scanned to reach another's.
    op.create_index(
        "ix_webhook_deliveries_endpoint_due",
        "webhook_deliveries",
        ["endpoint_id", "next_attempt_at"],
        postgresql_where=sa.text("status = 'pending'"),
    )


def downgrade() -> None:
    op.drop_index("ix_webhook_deliveries_endpoint_due", table_name="webhook_deliveries")
    op.drop_constraint("ck_webhook_endpoints_failures", "webhook_endpoints", type_="check")
    op.drop_column("webhook_endpoints", "circuit_open_until")
    op.drop_column("webhook_endpoints", "circuit_open_count")
    op.drop_column("webhook_endpoints", "consecutive_failures")
