"""Admin console persistence and business rules (Phase 7).

Every mutating admin action writes an ``audit_logs`` row in the same
transaction as the change. Credits are only ever moved through the append-only
``credit_ledger``; the wallet row is updated under a row lock.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import (
    APIError,
    IdempotencyConflictError,
    NotFoundError,
)
from app.core.logging import get_logger
from app.db.models import APIKey, AuditLog, CreditBalance, CreditLedger, UsageEvent, User
from app.schemas.admin import (
    AdminAuditLogEntry,
    AdminCircuitBreaker,
    AdminOverview,
    AdminUserDetail,
    AdminUserKey,
    AdminUserListResponse,
    AdminUserSummary,
    AdminUserUsageSummary,
)
from app.services.api_key_service import cache_key_for_hash
from app.services.circuit_breaker import BreakerStatus

ADJUSTMENT_IDEMPOTENCY_PREFIX = "admin_adjustment:"
MAX_PAGE = 200
logger = get_logger(__name__)


def _cap_value(value: int) -> int | None:
    """0 means "no cap"; expose that as null to the console."""
    return value if value > 0 else None


def _summary(user: User, balance: CreditBalance | int | None) -> AdminUserSummary:
    total = balance.balance if isinstance(balance, CreditBalance) else int(balance or 0)
    reserved = balance.reserved if isinstance(balance, CreditBalance) else 0
    return AdminUserSummary(
        id=str(user.id),
        email=user.email,
        display_name=user.display_name,
        role=user.role,
        status=user.status,
        balance_microcredits=total,
        reserved_microcredits=reserved,
        spend_cap_monthly_microcredits=_cap_value(user.spend_cap_monthly_microcredits),
        created_at=user.created_at,
        last_login_at=user.last_login_at,
    )


def breaker_payload(status: BreakerStatus) -> AdminCircuitBreaker:
    return AdminCircuitBreaker(
        day=status.day,
        spent_microcredits=status.spent_microcredits,
        baseline_microcredits=status.baseline_microcredits,
        cap_microcredits=status.cap_microcredits,
        remaining_microcredits=status.remaining_microcredits,
        tripped=status.tripped,
    )


class AdminService:
    """Admin queries and mutations scoped to one caller-owned session."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # -- reads ---------------------------------------------------------

    async def overview(self, breaker: BreakerStatus) -> AdminOverview:
        rows = await self._session.execute(
            select(User.status, func.count(User.id)).group_by(User.status)
        )
        counts = {status: int(count) for status, count in rows}
        total_balance = int(
            (
                await self._session.execute(
                    select(func.coalesce(func.sum(CreditBalance.balance), 0))
                )
            ).scalar_one()
            or 0
        )
        day_start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        spent_today = int(
            (
                await self._session.execute(
                    select(func.coalesce(func.sum(UsageEvent.cost_microcredits), 0)).where(
                        UsageEvent.created_at >= day_start
                    )
                )
            ).scalar_one()
            or 0
        )
        return AdminOverview(
            users_total=sum(counts.values()),
            users_active=counts.get("active", 0),
            users_suspended=counts.get("suspended", 0),
            total_balance_microcredits=total_balance,
            spent_today_microcredits=spent_today,
            circuit_breaker=breaker_payload(breaker),
        )

    async def list_users(
        self,
        *,
        query: str | None,
        status: str | None,
        limit: int,
        offset: int,
    ) -> AdminUserListResponse:
        limit = max(1, min(limit, MAX_PAGE))
        offset = max(0, offset)
        stmt = select(User, CreditBalance).outerjoin(
            CreditBalance, CreditBalance.user_id == User.id
        )
        count_stmt = select(func.count(User.id)).select_from(User)
        if query:
            pattern = f"%{query.strip()}%"
            predicate = or_(
                User.email.ilike(pattern),
                User.display_name.ilike(pattern),
            )
            stmt = stmt.where(predicate)
            count_stmt = count_stmt.where(predicate)
        if status:
            stmt = stmt.where(User.status == status)
            count_stmt = count_stmt.where(User.status == status)
        total = int((await self._session.execute(count_stmt)).scalar_one() or 0)
        rows = (
            await self._session.execute(
                stmt.order_by(User.created_at.desc(), User.id).limit(limit).offset(offset)
            )
        ).all()
        return AdminUserListResponse(
            items=[_summary(user, balance) for user, balance in rows],
            total=total,
            limit=limit,
            offset=offset,
        )

    async def _load_user(self, user_id: uuid.UUID) -> User:
        user = await self._session.get(User, user_id)
        if user is None:
            raise NotFoundError("User not found")
        return user

    async def get_user(self, user_id: uuid.UUID) -> AdminUserDetail:
        user = await self._load_user(user_id)
        balance = (
            await self._session.execute(
                select(CreditBalance).where(CreditBalance.user_id == user_id)
            )
        ).scalar_one_or_none()
        active_keys = int(
            (
                await self._session.execute(
                    select(func.count(APIKey.id)).where(
                        APIKey.user_id == user_id,
                        APIKey.revoked_at.is_(None),
                    )
                )
            ).scalar_one()
            or 0
        )
        since = datetime.now(UTC) - timedelta(days=7)
        usage = (
            await self._session.execute(
                select(
                    func.count(UsageEvent.id),
                    func.coalesce(func.sum(UsageEvent.prompt_tokens), 0),
                    func.coalesce(func.sum(UsageEvent.completion_tokens), 0),
                    func.coalesce(func.sum(UsageEvent.cost_microcredits), 0),
                ).where(UsageEvent.user_id == user_id, UsageEvent.created_at >= since)
            )
        ).one()
        return AdminUserDetail(
            id=str(user.id),
            email=user.email,
            display_name=user.display_name,
            role=user.role,
            status=user.status,
            created_at=user.created_at,
            last_login_at=user.last_login_at,
            balance_microcredits=balance.balance if balance else 0,
            reserved_microcredits=balance.reserved if balance else 0,
            spend_cap_monthly_microcredits=_cap_value(user.spend_cap_monthly_microcredits),
            active_key_count=active_keys,
            usage_last_7_days=AdminUserUsageSummary(
                requests=int(usage[0] or 0),
                prompt_tokens=int(usage[1] or 0),
                completion_tokens=int(usage[2] or 0),
                cost_microcredits=int(usage[3] or 0),
            ),
        )

    async def list_keys(self, user_id: uuid.UUID) -> list[AdminUserKey]:
        await self._load_user(user_id)
        keys = (
            await self._session.execute(
                select(APIKey).where(APIKey.user_id == user_id).order_by(APIKey.created_at.desc())
            )
        ).scalars()
        return [
            AdminUserKey(
                id=str(key.id),
                name=key.name,
                prefix=key.prefix,
                scopes=list(key.scopes),
                last_used_at=key.last_used_at,
                revoked_at=key.revoked_at,
                created_at=key.created_at,
            )
            for key in keys
        ]

    async def list_audit_logs(
        self,
        *,
        actor_id: uuid.UUID | None,
        action: str | None,
        limit: int,
        offset: int,
    ) -> list[AdminAuditLogEntry]:
        limit = max(1, min(limit, MAX_PAGE))
        offset = max(0, offset)
        stmt = select(AuditLog)
        if actor_id is not None:
            stmt = stmt.where(AuditLog.actor_id == actor_id)
        if action:
            stmt = stmt.where(AuditLog.action == action)
        rows = (
            await self._session.execute(
                stmt.order_by(AuditLog.created_at.desc(), AuditLog.id).limit(limit).offset(offset)
            )
        ).scalars()
        return [
            AdminAuditLogEntry(
                id=str(log.id),
                actor_id=str(log.actor_id) if log.actor_id else None,
                actor_type=log.actor_type,
                action=log.action,
                target_type=log.target_type,
                target_id=log.target_id,
                ip=log.ip,
                created_at=log.created_at,
                metadata=dict(log.metadata_json or {}),
            )
            for log in rows
        ]

    # -- writes --------------------------------------------------------

    def _audit(
        self,
        *,
        actor: User,
        action: str,
        target_type: str,
        target_id: str,
        ip: str | None,
        metadata: dict[str, Any],
    ) -> AuditLog:
        return AuditLog(
            id=uuid.uuid4(),
            actor_id=actor.id,
            actor_type="admin",
            action=action,
            target_type=target_type,
            target_id=target_id,
            ip=ip,
            metadata_json=metadata,
            created_at=datetime.now(UTC),
        )

    async def set_status(
        self,
        *,
        actor: User,
        user_id: uuid.UUID,
        status: str,
        ip: str | None,
        redis: Any | None = None,
    ) -> AdminUserDetail:
        user = await self._load_user(user_id)
        if user.id == actor.id and status == "suspended":
            raise APIError(
                "Administrators cannot suspend their own account",
                status_code=409,
                code="self_suspend",
            )
        previous = user.status
        user.status = status
        user.updated_at = datetime.now(UTC)
        self._session.add(
            self._audit(
                actor=actor,
                action=f"admin.user.{'suspend' if status == 'suspended' else 'reactivate'}",
                target_type="user",
                target_id=str(user.id),
                ip=ip,
                metadata={"previous_status": previous, "status": status},
            )
        )
        await self._session.flush()
        if redis is not None and status == "suspended":
            # Authentication caches the principal for up to a minute. Without
            # this purge a suspended user's keys keep working for that window.
            rows = await self._session.execute(
                select(APIKey.key_hash).where(
                    APIKey.user_id == user.id, APIKey.revoked_at.is_(None)
                )
            )
            for (key_hash,) in rows.all():
                try:
                    await redis.delete(cache_key_for_hash(key_hash))
                except Exception:  # pragma: no cover - cache outages fail open
                    logger.warning("admin_user_suspend_cache_delete_failed")
        return await self.get_user(user_id)

    async def set_spend_cap(
        self,
        *,
        actor: User,
        user_id: uuid.UUID,
        cap_microcredits: int,
        ip: str | None,
    ) -> AdminUserDetail:
        user = await self._load_user(user_id)
        previous = user.spend_cap_monthly_microcredits
        user.spend_cap_monthly_microcredits = cap_microcredits
        user.updated_at = datetime.now(UTC)
        self._session.add(
            self._audit(
                actor=actor,
                action="admin.spend_cap.update",
                target_type="user",
                target_id=str(user.id),
                ip=ip,
                metadata={
                    "previous_microcredits": previous,
                    "spend_cap_monthly_microcredits": cap_microcredits,
                },
            )
        )
        await self._session.flush()
        return await self.get_user(user_id)

    async def revoke_key(
        self,
        *,
        actor: User,
        user_id: uuid.UUID,
        key_id: uuid.UUID,
        ip: str | None,
        redis: Any | None = None,
    ) -> None:
        user = await self._load_user(user_id)
        key = await self._session.get(APIKey, key_id)
        if key is None or key.user_id != user.id:
            raise NotFoundError("API key not found")
        if key.revoked_at is None:
            key.revoked_at = datetime.now(UTC)
            key.updated_at = key.revoked_at
            self._session.add(
                self._audit(
                    actor=actor,
                    action="admin.api_key.revoke",
                    target_type="api_key",
                    target_id=str(key.id),
                    ip=ip,
                    metadata={"user_id": str(user.id), "name": key.name},
                )
            )
            await self._session.flush()
        # Purge even when already revoked: a prior cache delete may have failed.
        if redis is not None:
            try:
                await redis.delete(cache_key_for_hash(key.key_hash))
            except Exception:  # pragma: no cover - cache outages fail open
                logger.warning("admin_api_key_cache_delete_failed")

    async def record_breaker_reset(
        self,
        *,
        actor: User,
        ip: str | None,
        day: str,
        spent: int,
    ) -> None:
        self._session.add(
            self._audit(
                actor=actor,
                action="admin.circuit_breaker.reset",
                target_type="circuit_breaker",
                target_id=day,
                ip=ip,
                metadata={"day": day, "spent_microcredits": spent},
            )
        )
        await self._session.flush()

    async def adjust_credits(
        self,
        *,
        actor: User,
        user_id: uuid.UUID,
        amount_microcredits: int,
        reason: str,
        idempotency_key: str,
        ip: str | None,
    ) -> AdminUserDetail:
        user = await self._load_user(user_id)
        stored_key = f"{ADJUSTMENT_IDEMPOTENCY_PREFIX}{idempotency_key}"
        existing = (
            await self._session.execute(
                select(CreditLedger).where(CreditLedger.idempotency_key == stored_key)
            )
        ).scalar_one_or_none()
        if existing is not None:
            if existing.user_id != user.id or existing.amount_microcredits != amount_microcredits:
                raise IdempotencyConflictError(
                    "This idempotency key was already used for a different adjustment"
                )
            return await self.get_user(user_id)

        balance = (
            await self._session.execute(
                select(CreditBalance).where(CreditBalance.user_id == user.id).with_for_update()
            )
        ).scalar_one_or_none()
        if balance is None:
            balance = CreditBalance(id=uuid.uuid4(), user_id=user.id, balance=0, reserved=0)
            self._session.add(balance)
            await self._session.flush()
        new_balance = balance.balance + amount_microcredits
        if new_balance < 0:
            raise APIError(
                "Adjustment would take the wallet below zero",
                status_code=409,
                code="insufficient_credits",
            )
        now = datetime.now(UTC)
        balance.balance = new_balance
        if amount_microcredits > 0:
            balance.lifetime_purchased_microcredits += amount_microcredits
        balance.updated_at = now
        self._session.add(
            CreditLedger(
                id=uuid.uuid4(),
                user_id=user.id,
                type="adjustment",
                amount_microcredits=amount_microcredits,
                reference_id=str(actor.id),
                idempotency_key=stored_key,
                metadata_json={"reason": reason, "actor_id": str(actor.id)},
                created_at=now,
            )
        )
        self._session.add(
            self._audit(
                actor=actor,
                action="admin.credit.adjust",
                target_type="user",
                target_id=str(user.id),
                ip=ip,
                metadata={
                    "amount_microcredits": amount_microcredits,
                    "reason": reason,
                    "idempotency_key": idempotency_key,
                },
            )
        )
        await self._session.flush()
        return await self.get_user(user_id)


__all__ = ["ADJUSTMENT_IDEMPOTENCY_PREFIX", "AdminService", "breaker_payload"]
