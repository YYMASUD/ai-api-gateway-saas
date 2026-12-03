"""Admin console endpoints (Phase 7).

Every route requires a JWT whose user has ``role == "admin"``. Tenant ids are
validated by loading the row; the caller's own role is never taken from input.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response, status
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import require_admin
from app.db.models import User
from app.db.session import get_db
from app.schemas.admin import (
    AdminAuditLogEntry,
    AdminCircuitBreaker,
    AdminCreditAdjustment,
    AdminOverview,
    AdminSpendCapUpdate,
    AdminStatusUpdate,
    AdminUserDetail,
    AdminUserKey,
    AdminUserListResponse,
    AdminUserStatus,
)
from app.services.admin_service import AdminService, breaker_payload
from app.services.api_key_service import client_ip
from app.services.circuit_breaker import CircuitBreakerService, build_breaker

router = APIRouter(tags=["admin"])

SessionDep = Annotated[AsyncSession, Depends(get_db)]
AdminDep = Annotated[User, Depends(require_admin)]


def _service(session: AsyncSession) -> AdminService:
    return AdminService(session)


def _breaker(request: Request, session: AsyncSession) -> CircuitBreakerService:
    settings = request.app.state.settings
    redis: Redis | None = getattr(request.app.state, "redis", None)
    return build_breaker(
        session,
        cap_microcredits=settings.global_daily_spend_cap_microcredits,
        redis=redis,
    )


@router.get("/overview", response_model=AdminOverview)
async def overview(
    request: Request,
    session: SessionDep,
    actor: AdminDep,
) -> AdminOverview:
    return await _service(session).overview(await _breaker(request, session).status())


@router.get("/users", response_model=AdminUserListResponse)
async def list_users(
    session: SessionDep,
    actor: AdminDep,
    query: Annotated[str | None, Query(max_length=200)] = None,
    user_status: Annotated[AdminUserStatus | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> AdminUserListResponse:
    return await _service(session).list_users(
        query=query, status=user_status, limit=limit, offset=offset
    )


@router.get("/users/{user_id}", response_model=AdminUserDetail)
async def get_user(
    user_id: uuid.UUID,
    session: SessionDep,
    actor: AdminDep,
) -> AdminUserDetail:
    return await _service(session).get_user(user_id)


@router.patch("/users/{user_id}", response_model=AdminUserDetail)
async def update_user_status(
    user_id: uuid.UUID,
    body: AdminStatusUpdate,
    request: Request,
    session: SessionDep,
    actor: AdminDep,
) -> AdminUserDetail:
    redis: Redis | None = getattr(request.app.state, "redis", None)
    return await _service(session).set_status(
        actor=actor, user_id=user_id, status=body.status, ip=client_ip(request), redis=redis
    )


@router.put("/users/{user_id}/spend-cap", response_model=AdminUserDetail)
async def set_spend_cap(
    user_id: uuid.UUID,
    body: AdminSpendCapUpdate,
    request: Request,
    session: SessionDep,
    actor: AdminDep,
) -> AdminUserDetail:
    return await _service(session).set_spend_cap(
        actor=actor,
        user_id=user_id,
        cap_microcredits=body.spend_cap_monthly_microcredits,
        ip=client_ip(request),
    )


@router.get("/users/{user_id}/keys", response_model=list[AdminUserKey])
async def list_user_keys(
    user_id: uuid.UUID,
    session: SessionDep,
    actor: AdminDep,
) -> list[AdminUserKey]:
    return await _service(session).list_keys(user_id)


@router.post(
    "/users/{user_id}/keys/{key_id}/revoke",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def revoke_user_key(
    user_id: uuid.UUID,
    key_id: uuid.UUID,
    request: Request,
    session: SessionDep,
    actor: AdminDep,
) -> Response:
    redis: Redis | None = getattr(request.app.state, "redis", None)
    await _service(session).revoke_key(
        actor=actor, user_id=user_id, key_id=key_id, ip=client_ip(request), redis=redis
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/users/{user_id}/credits", response_model=AdminUserDetail)
async def adjust_user_credits(
    user_id: uuid.UUID,
    body: AdminCreditAdjustment,
    request: Request,
    session: SessionDep,
    actor: AdminDep,
) -> AdminUserDetail:
    return await _service(session).adjust_credits(
        actor=actor,
        user_id=user_id,
        amount_microcredits=body.amount_microcredits,
        reason=body.reason,
        idempotency_key=body.idempotency_key,
        ip=client_ip(request),
    )


@router.get("/audit-logs", response_model=list[AdminAuditLogEntry])
async def list_audit_logs(
    session: SessionDep,
    actor: AdminDep,
    actor_id: uuid.UUID | None = None,
    action: Annotated[str | None, Query(max_length=120)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[AdminAuditLogEntry]:
    return await _service(session).list_audit_logs(
        actor_id=actor_id, action=action, limit=limit, offset=offset
    )


@router.get("/circuit-breaker", response_model=AdminCircuitBreaker)
async def get_circuit_breaker(
    request: Request,
    session: SessionDep,
    actor: AdminDep,
) -> AdminCircuitBreaker:
    return breaker_payload(await _breaker(request, session).status())


@router.post("/circuit-breaker/reset", response_model=AdminCircuitBreaker)
async def reset_circuit_breaker(
    request: Request,
    session: SessionDep,
    actor: AdminDep,
) -> AdminCircuitBreaker:
    result = await _breaker(request, session).reset()
    await _service(session).record_breaker_reset(
        actor=actor, ip=client_ip(request), day=result.day, spent=result.spent_microcredits
    )
    return breaker_payload(result)


__all__ = ["router"]
