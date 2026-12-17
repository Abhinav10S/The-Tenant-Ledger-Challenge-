from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


MovementInputType = Literal["deposit", "withdrawal", "fee", "transfer"]


class MovementRequest(BaseModel):
    client_ref: str = Field(..., min_length=2, max_length=64)
    movement_type: MovementInputType
    amount: str | int
    currency: str = Field(..., min_length=3, max_length=3)
    effective_at: str
    external_id: str | None = Field(default=None, max_length=128)
    counterparty_ref: str | None = Field(default=None, min_length=2, max_length=64)
    description: str | None = Field(default=None, max_length=256)

    @field_validator("amount", mode="before")
    @classmethod
    def _reject_bool_and_float(cls, v: Any) -> Any:
        if isinstance(v, (bool, float)):
            raise ValueError("amount must be a decimal string or integer, not bool or float")
        return v


class BulkMovementRequest(BaseModel):
    movements: list[dict[str, Any]] = Field(..., min_length=1)


class MovementRecordOut(BaseModel):
    id: str
    client_ref: str
    movement_type: str
    currency: str
    amount: str
    signed_amount: str
    effective_at: datetime
    recorded_at: datetime
    external_id: str | None = None
    counterparty_ref: str | None = None
    transfer_group_id: str | None = None
    reverses_entry_id: str | None = None
    supersedes_entry_id: str | None = None
    description: str | None = None
    flagged_suspicious: bool = False
    suspicious_reason: str | None = None
    recorded_by: str | None = None


class SupportMovementRecordOut(BaseModel):
    """Least-privilege movement view for support staff."""

    id: str
    client_ref: str
    movement_type: str
    currency: str
    amount: str
    signed_amount: str
    effective_at: datetime
    description: str | None = None
    is_reversal: bool = False


class MovementResultOut(BaseModel):
    status: Literal["accepted", "duplicate"]
    entry: MovementRecordOut
    counterparty_entry: MovementRecordOut | None = None


class BulkRowResultOut(BaseModel):
    row_index: int
    external_id: str | None = None
    status: Literal["accepted", "duplicate", "rejected"]
    entry_id: str | None = None
    counterparty_entry_id: str | None = None
    flagged_suspicious: bool = False
    suspicious_reason: str | None = None
    error: str | None = None


class BulkMovementResponse(BaseModel):
    batch_id: str
    total_rows: int
    accepted_count: int
    duplicate_count: int
    rejected_count: int
    results: list[BulkRowResultOut]


class ReverseRequest(BaseModel):
    reason: str = Field(..., min_length=3, max_length=256)
    effective_at: str | None = None


class CorrectRequest(BaseModel):
    reason: str = Field(..., min_length=3, max_length=256)
    replacement: MovementRequest


class CorrectionResponse(BaseModel):
    reversed_entry_ids: list[str]
    reversal_entry_ids: list[str]
    replacement_entry: MovementRecordOut
    replacement_counterparty_entry: MovementRecordOut | None = None


class CurrencyBalanceOut(BaseModel):
    currency: str
    balance: str
    balance_minor: int
    entry_count: int


class ClientBalanceResponse(BaseModel):
    client_ref: str
    as_of: datetime | None
    recorded_as_of: datetime | None = None
    balances: list[CurrencyBalanceOut]


class MonthlySummaryItemOut(BaseModel):
    year_month: str
    currency: str
    inflows: str
    outflows: str
    fees: str
    transfers_in: str
    transfers_out: str
    reversals_net: str
    net_change: str
    closing_balance: str
    entry_count: int


class MonthlySummaryResponse(BaseModel):
    client_ref: str
    summaries: list[MonthlySummaryItemOut]


class AuditLogOut(BaseModel):
    id: str
    actor_id: str
    actor_role: str
    action: str
    resource_type: str
    resource_id: str
    reason: str | None
    before_state: dict[str, Any] | None
    after_state: dict[str, Any] | None
    created_at: datetime
