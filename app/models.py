import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    event,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_uuid() -> str:
    return str(uuid.uuid4())


class Firm(Base):
    __tablename__ = "firms"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    allow_overdraft: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    firm_id: Mapped[str] = mapped_column(String(64), ForeignKey("firms.id"), nullable=False, index=True)
    actor_id: Mapped[str] = mapped_column(String(64), nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "role IN ('support', 'analyst', 'advisor', 'compliance')",
            name="ck_api_keys_role",
        ),
    )


class ClientAccount(Base):
    """Per-firm, per-client, per-currency balance anchor used for concurrency locking."""

    __tablename__ = "client_accounts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    firm_id: Mapped[str] = mapped_column(String(64), ForeignKey("firms.id"), nullable=False)
    client_ref: Mapped[str] = mapped_column(String(64), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    balance_minor: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    entry_count: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    __table_args__ = (
        UniqueConstraint("firm_id", "client_ref", "currency", name="uq_client_account"),
        Index("ix_client_account_firm_client", "firm_id", "client_ref"),
    )


class LedgerEntry(Base):
    """Immutable append-only money-movement ledger entry."""

    __tablename__ = "ledger_entries"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    firm_id: Mapped[str] = mapped_column(String(64), ForeignKey("firms.id"), nullable=False)
    client_ref: Mapped[str] = mapped_column(String(64), nullable=False)
    movement_type: Mapped[str] = mapped_column(String(24), nullable=False)
    leg: Mapped[str] = mapped_column(String(16), default="single", nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    signed_amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)

    external_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    transfer_group_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    counterparty_ref: Mapped[str | None] = mapped_column(String(64), nullable=True)

    reverses_entry_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("ledger_entries.id"), nullable=True
    )
    supersedes_entry_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("ledger_entries.id"), nullable=True
    )

    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    recorded_by: Mapped[str] = mapped_column(String(64), nullable=False)

    description: Mapped[str | None] = mapped_column(String(256), nullable=True)
    batch_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    flagged_suspicious: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    suspicious_reason: Mapped[str | None] = mapped_column(String(256), nullable=True)

    __table_args__ = (
        CheckConstraint("amount_minor > 0", name="ck_ledger_amount_positive"),
        CheckConstraint("signed_amount_minor != 0", name="ck_ledger_signed_nonzero"),
        CheckConstraint(
            "movement_type IN ('deposit', 'withdrawal', 'fee', 'transfer_in', 'transfer_out', 'reversal')",
            name="ck_ledger_movement_type",
        ),
        UniqueConstraint("firm_id", "external_id", "leg", name="uq_ledger_firm_external_leg"),
        UniqueConstraint("reverses_entry_id", name="uq_ledger_single_reversal"),
        Index("ix_ledger_firm_client_eff", "firm_id", "client_ref", "effective_at"),
        Index("ix_ledger_firm_client_cur_eff", "firm_id", "client_ref", "currency", "effective_at"),
        Index("ix_ledger_firm_hash", "firm_id", "content_hash"),
        Index("ix_ledger_firm_flagged", "firm_id", "flagged_suspicious", "recorded_at"),
    )


class MonthlyClientSummary(Base):
    """Incrementally maintained monthly summary per (firm, client, currency, YYYY-MM)."""

    __tablename__ = "monthly_client_summaries"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    firm_id: Mapped[str] = mapped_column(String(64), ForeignKey("firms.id"), nullable=False)
    client_ref: Mapped[str] = mapped_column(String(64), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    year_month: Mapped[str] = mapped_column(String(7), nullable=False)  # YYYY-MM

    inflows_minor: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    outflows_minor: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    fees_minor: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    transfers_in_minor: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    transfers_out_minor: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    reversals_net_minor: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    net_change_minor: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    entry_count: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)

    __table_args__ = (
        UniqueConstraint("firm_id", "client_ref", "currency", "year_month", name="uq_monthly_summary"),
        Index("ix_monthly_firm_client_ym", "firm_id", "client_ref", "year_month"),
    )


class AuditLog(Base):
    """Immutable append-only compliance audit trail."""

    __tablename__ = "audit_logs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    firm_id: Mapped[str] = mapped_column(String(64), ForeignKey("firms.id"), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(64), nullable=False)
    actor_role: Mapped[str] = mapped_column(String(32), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_type: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_id: Mapped[str] = mapped_column(String(64), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(256), nullable=True)
    before_state: Mapped[str | None] = mapped_column(Text, nullable=True)
    after_state: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    __table_args__ = (
        Index("ix_audit_firm_created", "firm_id", "created_at"),
        Index("ix_audit_firm_resource", "firm_id", "resource_type", "resource_id"),
    )


def _forbid_mutation(*_args, **_kwargs) -> None:
    raise RuntimeError("Ledger entries and audit logs are immutable and cannot be updated or deleted")


for _immutable_cls in (LedgerEntry, AuditLog):
    event.listen(_immutable_cls, "before_update", _forbid_mutation)
    event.listen(_immutable_cls, "before_delete", _forbid_mutation)
