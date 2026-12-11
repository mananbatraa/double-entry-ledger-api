"""API keys, and idempotency keys scoped to the API key that sent them.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-11
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "api_keys",
        sa.Column("id", pg.UUID(as_uuid=True), primary_key=True),
        sa.Column("public_id", sa.String(12), nullable=False, unique=True),
        sa.Column("secret_sha256", sa.LargeBinary, nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("scopes", pg.ARRAY(sa.Text), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("last_used_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("cardinality(scopes) > 0", name="ck_api_keys_scopes"),
        sa.CheckConstraint("public_id ~ '^[0-9a-f]{12}$'", name="ck_api_keys_public_id"),
        sa.CheckConstraint("octet_length(secret_sha256) = 32", name="ck_api_keys_digest"),
    )
    # Existing keys belong to the anonymous owner ""; the primary key gains the owner so
    # two API keys may use the same Idempotency-Key without seeing each other's responses.
    op.add_column(
        "idempotency_keys",
        sa.Column("owner", sa.String(64), nullable=False, server_default=""),
    )
    op.drop_constraint("idempotency_keys_pkey", "idempotency_keys", type_="primary")
    op.create_primary_key("idempotency_keys_pkey", "idempotency_keys", ["owner", "scope", "key"])


def downgrade() -> None:
    op.execute("DELETE FROM idempotency_keys WHERE owner <> ''")
    op.drop_constraint("idempotency_keys_pkey", "idempotency_keys", type_="primary")
    op.create_primary_key("idempotency_keys_pkey", "idempotency_keys", ["scope", "key"])
    op.drop_column("idempotency_keys", "owner")
    op.drop_table("api_keys")
