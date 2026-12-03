"""Admin console request and response contracts (Phase 7)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator

AdminUserStatus = Literal["active", "suspended"]


class AdminCircuitBreaker(BaseModel):
    """Gateway-wide spend guard snapshot for one UTC day."""

    day: str
    spent_microcredits: int
    baseline_microcredits: int
    cap_microcredits: int
    remaining_microcredits: int | None
    tripped: bool


class AdminOverview(BaseModel):
    users_total: int
    users_active: int
    users_suspended: int
    total_balance_microcredits: int
    spent_today_microcredits: int
    circuit_breaker: AdminCircuitBreaker


class AdminUserSummary(BaseModel):
    id: str
    email: str
    display_name: str | None
    role: str
    status: str
    balance_microcredits: int
    reserved_microcredits: int
    spend_cap_monthly_microcredits: int | None
    created_at: datetime
    last_login_at: datetime | None


class AdminUserListResponse(BaseModel):
    items: list[AdminUserSummary]
    total: int
    limit: int
    offset: int


class AdminUserUsageSummary(BaseModel):
    requests: int
    prompt_tokens: int
    completion_tokens: int
    cost_microcredits: int


class AdminUserDetail(BaseModel):
    id: str
    email: str
    display_name: str | None
    role: str
    status: str
    created_at: datetime
    last_login_at: datetime | None
    balance_microcredits: int
    reserved_microcredits: int
    spend_cap_monthly_microcredits: int | None
    active_key_count: int
    usage_last_7_days: AdminUserUsageSummary


class AdminUserKey(BaseModel):
    id: str
    name: str
    prefix: str
    scopes: list[str]
    last_used_at: datetime | None
    revoked_at: datetime | None
    created_at: datetime


class AdminAuditLogEntry(BaseModel):
    id: str
    actor_id: str | None
    actor_type: str
    action: str
    target_type: str | None
    target_id: str | None
    ip: str | None
    created_at: datetime
    metadata: dict | None = None


class AdminStatusUpdate(BaseModel):
    status: AdminUserStatus


class AdminSpendCapUpdate(BaseModel):
    spend_cap_monthly_microcredits: int = Field(ge=0, le=1_000_000_000_000)


class AdminCreditAdjustment(BaseModel):
    """Signed credit movement; positive grants, negative debits."""

    amount_microcredits: int
    reason: str = Field(min_length=1, max_length=500)
    idempotency_key: str = Field(min_length=1, max_length=120)

    @field_validator("amount_microcredits")
    @classmethod
    def _non_zero(cls, value: int) -> int:
        if value == 0:
            raise ValueError("amount_microcredits must not be zero")
        return value


__all__ = [
    "AdminAuditLogEntry",
    "AdminCircuitBreaker",
    "AdminCreditAdjustment",
    "AdminOverview",
    "AdminSpendCapUpdate",
    "AdminStatusUpdate",
    "AdminUserDetail",
    "AdminUserKey",
    "AdminUserListResponse",
    "AdminUserStatus",
    "AdminUserSummary",
    "AdminUserUsageSummary",
]
