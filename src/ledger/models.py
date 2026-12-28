"""SQLAlchemy ORM models. The schema itself is owned by the Alembic migrations, which also
install the database-level guards (immutability and balance triggers) that the ORM cannot
express."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, ClassVar

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from ledger.domain import (
    AccountType,
    DeliveryStatus,
    Direction,
    HoldStatus,
    MatchMethod,
    ReconciliationItemKind,
    ReconciliationStatus,
    signed_balance,
)


class Base(DeclarativeBase):
    type_annotation_map: ClassVar[dict[Any, Any]] = {dict[str, Any]: JSONB}


def _enum(cls: type[Any], name: str) -> Enum:
    return Enum(cls, name=name, values_callable=lambda e: [m.value for m in e])


class Account(Base):
    __tablename__ = "accounts"
    #: Fetch server-generated columns (seq, created_at) with RETURNING on insert.
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012
    __table_args__ = (
        UniqueConstraint("id", "currency", name="uq_accounts_id_currency"),
        CheckConstraint("currency ~ '^[A-Z]{3}$'", name="ck_accounts_currency_iso"),
        CheckConstraint("debit_total >= 0 AND credit_total >= 0", name="ck_accounts_totals"),
        CheckConstraint("held_total >= 0", name="ck_accounts_held_total"),
        CheckConstraint(
            "allow_negative OR CASE WHEN normal_balance = 'debit' "
            "THEN debit_total - credit_total ELSE credit_total - debit_total END >= held_total",
            name="ck_accounts_no_overdraft",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    code: Mapped[str] = mapped_column(String(200), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    type: Mapped[AccountType] = mapped_column(_enum(AccountType, "account_type"))
    normal_balance: Mapped[Direction] = mapped_column(_enum(Direction, "direction"))
    currency: Mapped[str] = mapped_column(String(3))
    allow_negative: Mapped[bool] = mapped_column(Boolean)
    debit_total: Mapped[int] = mapped_column(BigInteger, default=0)
    credit_total: Mapped[int] = mapped_column(BigInteger, default=0)
    #: Sum of this account's pending holds: still in ``balance``, but not spendable.
    held_total: Mapped[int] = mapped_column(BigInteger, default=0)
    #: Bumped on every balance or hold change; lets clients detect concurrent movement.
    version: Mapped[int] = mapped_column(BigInteger, default=0)
    metadata_: Mapped[dict[str, Any]] = mapped_column("metadata", default=dict)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    @property
    def balance(self) -> int:
        return signed_balance(self.normal_balance, self.debit_total, self.credit_total)

    @property
    def available(self) -> int:
        """What can still be spent or held."""
        return self.balance - self.held_total


class JournalEntry(Base):
    __tablename__ = "journal_entries"
    #: Fetch server-generated columns (seq, created_at) with RETURNING on insert.
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    #: Monotonic ledger sequence, used for ordering and cursor pagination.
    seq: Mapped[int] = mapped_column(BigInteger, Identity(always=True), unique=True)
    description: Mapped[str] = mapped_column(Text, default="")
    external_ref: Mapped[str | None] = mapped_column(String(200), index=True)
    effective_date: Mapped[dt.date] = mapped_column(Date, index=True)
    reverses_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("journal_entries.id"), unique=True
    )
    metadata_: Mapped[dict[str, Any]] = mapped_column("metadata", default=dict)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    postings: Mapped[list[Posting]] = relationship(
        back_populates="entry", order_by="Posting.seq", lazy="selectin"
    )


class Posting(Base):
    __tablename__ = "postings"
    #: Fetch server-generated columns (seq, created_at) with RETURNING on insert.
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012
    __table_args__ = (
        # Composite FK: a posting's currency must be its account's currency.
        ForeignKeyConstraint(
            ["account_id", "currency"],
            ["accounts.id", "accounts.currency"],
            name="fk_postings_account_currency",
        ),
        CheckConstraint("amount > 0", name="ck_postings_amount_positive"),
        Index("ix_postings_account_seq", "account_id", "seq"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    seq: Mapped[int] = mapped_column(BigInteger, Identity(always=True), unique=True)
    entry_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("journal_entries.id"), index=True
    )
    account_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    direction: Mapped[Direction] = mapped_column(_enum(Direction, "direction"))
    amount: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(String(3))
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    entry: Mapped[JournalEntry] = relationship(back_populates="postings")


class Hold(Base):
    """Money reserved on ``source`` for a later transfer to ``destination``."""

    __tablename__ = "holds"
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012
    __table_args__ = (
        ForeignKeyConstraint(
            ["source_account_id", "currency"],
            ["accounts.id", "accounts.currency"],
            name="fk_holds_source_currency",
        ),
        ForeignKeyConstraint(
            ["destination_account_id", "currency"],
            ["accounts.id", "accounts.currency"],
            name="fk_holds_destination_currency",
        ),
        CheckConstraint("amount > 0", name="ck_holds_amount_positive"),
        CheckConstraint(
            "source_account_id <> destination_account_id", name="ck_holds_distinct_accounts"
        ),
        CheckConstraint(
            "(status = 'pending') = (resolved_at IS NULL) "
            "AND (status = 'captured') = (entry_id IS NOT NULL) "
            "AND (status = 'captured') = (captured_amount IS NOT NULL) "
            "AND (captured_amount IS NULL OR captured_amount BETWEEN 1 AND amount)",
            name="ck_holds_shape",
        ),
        Index("ix_holds_source_seq", "source_account_id", "seq"),
        # The sweeper's scan, and the same per account for on-demand expiry.
        Index("ix_holds_pending_expiry", "expires_at", postgresql_where=text("status = 'pending'")),
        Index(
            "ix_holds_source_pending_expiry",
            "source_account_id",
            "expires_at",
            postgresql_where=text("status = 'pending'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    seq: Mapped[int] = mapped_column(BigInteger, Identity(always=True), unique=True)
    source_account_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    destination_account_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    amount: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(String(3))
    status: Mapped[HoldStatus] = mapped_column(
        _enum(HoldStatus, "hold_status"), default=HoldStatus.PENDING
    )
    captured_amount: Mapped[int | None] = mapped_column(BigInteger)
    #: The journal entry the capture posted.
    entry_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("journal_entries.id"), unique=True
    )
    description: Mapped[str] = mapped_column(Text, default="")
    external_ref: Mapped[str | None] = mapped_column(String(200), index=True)
    metadata_: Mapped[dict[str, Any]] = mapped_column("metadata", default=dict)
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))
    resolved_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class IdempotencyRecord(Base):
    __tablename__ = "idempotency_keys"

    #: The API key that sent the request ("" when auth is off): keys are per caller, so
    #: one client can neither collide with nor replay another client's response.
    owner: Mapped[str] = mapped_column(String(64), primary_key=True, server_default="")
    scope: Mapped[str] = mapped_column(String(200), primary_key=True)
    key: Mapped[str] = mapped_column(String(255), primary_key=True)
    request_hash: Mapped[str] = mapped_column(String(64))
    response_status: Mapped[int] = mapped_column(Integer)
    response_body: Mapped[dict[str, Any]] = mapped_column()
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )


class ApiKey(Base):
    """A client credential. Only a SHA-256 digest of the secret is stored; the full key
    (``ldgr_<public_id>_<secret>``) is shown once, at creation."""

    __tablename__ = "api_keys"
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012
    __table_args__ = (
        CheckConstraint("cardinality(scopes) > 0", name="ck_api_keys_scopes"),
        CheckConstraint("public_id ~ '^[0-9a-f]{12}$'", name="ck_api_keys_public_id"),
        CheckConstraint("octet_length(secret_sha256) = 32", name="ck_api_keys_digest"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    public_id: Mapped[str] = mapped_column(String(12), unique=True)
    secret_sha256: Mapped[bytes] = mapped_column(LargeBinary)
    name: Mapped[str] = mapped_column(String(200))
    scopes: Mapped[list[str]] = mapped_column(ARRAY(Text))
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    expires_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))


# --------------------------------------------------------------------------- webhooks


class WebhookEndpoint(Base):
    __tablename__ = "webhook_endpoints"
    __table_args__ = (
        CheckConstraint(
            "consecutive_failures >= 0 AND circuit_open_count >= 0",
            name="ck_webhook_endpoints_failures",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    url: Mapped[str] = mapped_column(String(2000))
    description: Mapped[str] = mapped_column(String(500), default="")
    #: Event types this endpoint receives; empty means every type.
    event_types: Mapped[list[str]] = mapped_column(ARRAY(String(100)), default=list)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    secret: Mapped[str] = mapped_column(String(200))
    #: After a rotation the old secret keeps signing (alongside the new one) until expiry.
    previous_secret: Mapped[str | None] = mapped_column(String(200))
    previous_secret_expires_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    disabled_reason: Mapped[str | None] = mapped_column(String(500))
    #: Failed attempts since the last success (circuit breaker input).
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    #: Times the circuit opened since it last closed (first trip, then each failed
    #: probe); the cooldown doubles with each.
    circuit_open_count: Mapped[int] = mapped_column(Integer, default=0)
    #: Set while the circuit is tripped: deliveries wait until this time, then one probe
    #: goes out (half-open). Cleared by a successful attempt.
    circuit_open_until: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    def subscribes_to(self, event_type: str) -> bool:
        return not self.event_types or event_type in self.event_types


class WebhookEvent(Base):
    """Transactional outbox: written in the same transaction as the change it reports."""

    __tablename__ = "webhook_events"
    __table_args__ = (Index("ix_webhook_events_type_seq", "type", "seq"),)
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    seq: Mapped[int] = mapped_column(BigInteger, Identity(always=True), unique=True)
    type: Mapped[str] = mapped_column(String(100))
    payload: Mapped[dict[str, Any]] = mapped_column()
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class WebhookDelivery(Base):
    __tablename__ = "webhook_deliveries"
    __table_args__ = (
        UniqueConstraint("event_id", "endpoint_id", name="uq_webhook_deliveries_event_endpoint"),
        CheckConstraint("attempts >= 0 AND max_attempts >= 1", name="ck_webhook_attempts"),
        # The worker's queue scan: only pending rows, in due order.
        Index(
            "ix_webhook_deliveries_due",
            "next_attempt_at",
            postgresql_where=text("status = 'pending'"),
        ),
        Index("ix_webhook_deliveries_endpoint", "endpoint_id", "created_at"),
        # The claim query's per-endpoint walk (fair share per endpoint).
        Index(
            "ix_webhook_deliveries_endpoint_due",
            "endpoint_id",
            "next_attempt_at",
            postgresql_where=text("status = 'pending'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    event_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("webhook_events.id"))
    endpoint_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("webhook_endpoints.id")
    )
    status: Mapped[DeliveryStatus] = mapped_column(
        _enum(DeliveryStatus, "webhook_delivery_status"), default=DeliveryStatus.PENDING
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer)
    next_attempt_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))
    last_status_code: Mapped[int | None] = mapped_column(Integer)
    last_error: Mapped[str | None] = mapped_column(String(1000))
    delivered_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    event: Mapped[WebhookEvent] = relationship(lazy="joined")
    endpoint: Mapped[WebhookEndpoint] = relationship(lazy="joined")
    attempt_log: Mapped[list[WebhookAttempt]] = relationship(
        order_by="WebhookAttempt.attempt", lazy="selectin", viewonly=True
    )


class WebhookAttempt(Base):
    __tablename__ = "webhook_attempts"
    __table_args__ = (
        UniqueConstraint("delivery_id", "attempt", name="uq_webhook_attempts_delivery_attempt"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    delivery_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("webhook_deliveries.id")
    )
    attempt: Mapped[int] = mapped_column(Integer)
    status_code: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(String(1000))
    response_body: Mapped[str | None] = mapped_column(String(1000))
    duration_ms: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


# --------------------------------------------------------------------------- reconciliation


class ReconciliationRun(Base):
    """One statement checked against one account. Append-only: a re-check is a new run."""

    __tablename__ = "reconciliation_runs"
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012
    __table_args__ = (
        CheckConstraint("period_start <= period_end", name="ck_reconciliation_runs_period"),
        CheckConstraint("date_window_days >= 0", name="ck_reconciliation_runs_window"),
        Index("ix_reconciliation_runs_account_seq", "account_id", "seq"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    seq: Mapped[int] = mapped_column(BigInteger, Identity(always=True), unique=True)
    account_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("accounts.id"))
    currency: Mapped[str] = mapped_column(String(3))
    status: Mapped[ReconciliationStatus] = mapped_column(
        _enum(ReconciliationStatus, "reconciliation_status")
    )
    statement_sha256: Mapped[str] = mapped_column(String(64))
    statement_filename: Mapped[str | None] = mapped_column(String(255))
    period_start: Mapped[dt.date] = mapped_column(Date)
    period_end: Mapped[dt.date] = mapped_column(Date)
    date_window_days: Mapped[int] = mapped_column(Integer)
    statement_lines: Mapped[int] = mapped_column(Integer)
    matched: Mapped[int] = mapped_column(Integer)
    amount_mismatches: Mapped[int] = mapped_column(Integer)
    statement_only: Mapped[int] = mapped_column(Integer)
    ledger_only: Mapped[int] = mapped_column(Integer)
    statement_total: Mapped[int] = mapped_column(BigInteger)
    ledger_total: Mapped[int] = mapped_column(BigInteger)
    ledger_opening_balance: Mapped[int] = mapped_column(BigInteger)
    ledger_closing_balance: Mapped[int] = mapped_column(BigInteger)
    #: The ledger balances moved to the statement's dates: entries that matched a statement
    #: line across the period boundary are counted on the statement's side of it.
    adjusted_opening_balance: Mapped[int] = mapped_column(BigInteger)
    adjusted_closing_balance: Mapped[int] = mapped_column(BigInteger)
    statement_opening_balance: Mapped[int | None] = mapped_column(BigInteger)
    statement_closing_balance: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class ReconciliationItem(Base):
    __tablename__ = "reconciliation_items"
    __table_args__ = (
        UniqueConstraint("run_id", "position", name="uq_reconciliation_items_run_position"),
        # Each kind carries exactly the sides it describes.
        CheckConstraint(
            "CASE kind "
            "WHEN 'statement_only' THEN statement_line IS NOT NULL AND entry_id IS NULL "
            "WHEN 'ledger_only' THEN statement_line IS NULL AND entry_id IS NOT NULL "
            "ELSE statement_line IS NOT NULL AND entry_id IS NOT NULL AND method IS NOT NULL "
            "END",
            name="ck_reconciliation_items_shape",
        ),
        Index("ix_reconciliation_items_run_kind", "run_id", "kind", "position"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("reconciliation_runs.id")
    )
    position: Mapped[int] = mapped_column(Integer)
    kind: Mapped[ReconciliationItemKind] = mapped_column(
        _enum(ReconciliationItemKind, "reconciliation_item_kind")
    )
    method: Mapped[MatchMethod | None] = mapped_column(_enum(MatchMethod, "match_method"))
    statement_line: Mapped[int | None] = mapped_column(Integer)
    statement_date: Mapped[dt.date | None] = mapped_column(Date)
    statement_amount: Mapped[int | None] = mapped_column(BigInteger)
    statement_reference: Mapped[str | None] = mapped_column(String(200))
    statement_description: Mapped[str | None] = mapped_column(String(500))
    statement_transaction_id: Mapped[str | None] = mapped_column(String(200))
    entry_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("journal_entries.id")
    )
    ledger_date: Mapped[dt.date | None] = mapped_column(Date)
    ledger_amount: Mapped[int | None] = mapped_column(BigInteger)
    ledger_reference: Mapped[str | None] = mapped_column(String(200))

    @property
    def difference(self) -> int | None:
        if self.statement_amount is None or self.ledger_amount is None:
            return None
        return self.statement_amount - self.ledger_amount
