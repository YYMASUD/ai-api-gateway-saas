"""Account self-service: GDPR data export and account deletion.

* ``GET /account/export`` returns everything the gateway holds about the
  caller: profile, key metadata, wallet, ledger, payments and usage aggregates.
  Prompts and completions are never stored, so they cannot appear here.
* ``DELETE /account`` anonymises the profile and revokes every key. Ledger,
  payment and audit rows are retained because financial and security records
  must survive account closure; they are keyed by the now-anonymised user id.

Both endpoints require a dashboard JWT and write an audit row.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user, request_settings
from app.core.errors import APIError
from app.core.logging import get_logger
from app.db.models import APIKey, AuditLog, CreditBalance, CreditLedger, Payment, UsageEvent, User
from app.db.session import get_db
from app.services.api_key_service import APIKeyService, SQLAlchemyAPIKeyRepository, client_ip

logger = get_logger(__name__)

router = APIRouter(tags=["account"])

EXPORT_VERSION = 1


class DeleteAccountRequest(BaseModel):
    """Deletion requires typing the account email, so a stray click cannot do it."""

    confirmation: str = Field(min_length=1, max_length=320)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _anonymised_email(user_id: uuid.UUID) -> str:
    return f"deleted+{user_id}@deleted.invalid"


@router.get("/export")
async def export_account(
    request: Request,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> JSONResponse:
    """Return a machine-readable export of the caller's data."""
    keys = (
        (
            await session.execute(
                select(APIKey).where(APIKey.user_id == user.id).order_by(APIKey.created_at)
            )
        )
        .scalars()
        .all()
    )
    ledger = (
        (
            await session.execute(
                select(CreditLedger)
                .where(CreditLedger.user_id == user.id)
                .order_by(CreditLedger.created_at)
            )
        )
        .scalars()
        .all()
    )
    payments = (
        (
            await session.execute(
                select(Payment).where(Payment.user_id == user.id).order_by(Payment.created_at)
            )
        )
        .scalars()
        .all()
    )
    usage_rows = (
        await session.execute(
            select(
                UsageEvent.model,
                func.count(UsageEvent.id),
                func.coalesce(func.sum(UsageEvent.prompt_tokens), 0),
                func.coalesce(func.sum(UsageEvent.completion_tokens), 0),
                func.coalesce(func.sum(UsageEvent.cost_microcredits), 0),
            )
            .where(UsageEvent.user_id == user.id)
            .group_by(UsageEvent.model)
            .order_by(UsageEvent.model)
        )
    ).all()
    balance = (
        await session.execute(select(CreditBalance).where(CreditBalance.user_id == user.id))
    ).scalar_one_or_none()

    payload: dict[str, Any] = {
        "export_version": EXPORT_VERSION,
        "exported_at": datetime.now(UTC).isoformat(),
        "user": {
            "id": str(user.id),
            "email": user.email,
            "display_name": user.display_name,
            "role": user.role,
            "status": user.status,
            "created_at": _iso(user.created_at),
            "last_login_at": _iso(user.last_login_at),
            "spend_cap_monthly_microcredits": user.spend_cap_monthly_microcredits,
        },
        "wallet": {
            "balance_microcredits": int(balance.balance) if balance else 0,
            "reserved_microcredits": int(balance.reserved) if balance else 0,
        },
        "api_keys": [
            {
                "id": str(key.id),
                "name": key.name,
                "prefix": f"sk_live_{key.prefix}",
                "scopes": list(key.scopes),
                "created_at": _iso(key.created_at),
                "last_used_at": _iso(key.last_used_at),
                "revoked_at": _iso(key.revoked_at),
            }
            for key in keys
        ],
        "credit_ledger": [
            {
                "id": str(entry.id),
                "type": entry.type,
                "amount_microcredits": int(entry.amount_microcredits),
                "reference_id": entry.reference_id,
                "created_at": _iso(entry.created_at),
            }
            for entry in ledger
        ],
        "payments": [
            {
                "id": str(payment.id),
                "amount_cents": int(payment.amount_cents),
                "currency": payment.currency,
                "credits_granted_microcredits": int(payment.credits_granted),
                "status": payment.status,
                "created_at": _iso(payment.created_at),
            }
            for payment in payments
        ],
        "usage_by_model": [
            {
                "model": row[0],
                "requests": int(row[1]),
                "prompt_tokens": int(row[2]),
                "completion_tokens": int(row[3]),
                "cost_microcredits": int(row[4]),
            }
            for row in usage_rows
        ],
        "notes": {
            "prompts_stored": False,
            "retention": (
                "Ledger, payment and audit records are retained for accounting and "
                "security after account deletion; prompts and completions are never stored."
            ),
        },
    }
    await _audit(session, user, request, action="account.export", target_type="user")
    await session.commit()
    filename = f"gateway-export-{user.id}.json"
    return JSONResponse(
        content=payload,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.delete("", status_code=status.HTTP_202_ACCEPTED)
async def delete_account(
    payload: DeleteAccountRequest,
    request: Request,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, str]:
    """Anonymise the account and revoke all API keys."""
    if payload.confirmation.strip().lower() != user.email.lower():
        raise APIError(
            "Confirmation does not match the account email",
            status_code=400,
            code="invalid_confirmation",
        )

    settings = request_settings(request)
    redis: Redis | None = getattr(request.app.state, "redis", None)
    key_service = APIKeyService(SQLAlchemyAPIKeyRepository(session), settings, redis)
    keys = (
        (
            await session.execute(
                select(APIKey).where(APIKey.user_id == user.id, APIKey.revoked_at.is_(None))
            )
        )
        .scalars()
        .all()
    )
    now = datetime.now(UTC)
    for key in keys:
        key.revoked_at = now
        key.updated_at = now
        await key_service.purge_cache(key.key_hash)

    user.email = _anonymised_email(user.id)
    user.display_name = None
    user.password_hash = None
    user.auth_provider_id = None
    user.stripe_customer_id = None
    user.status = "suspended"
    user.updated_at = now

    await _audit(
        session,
        user,
        request,
        action="account.delete",
        target_type="user",
        metadata={"keys_revoked": len(keys)},
    )
    await session.commit()
    logger.info("account_deleted", user_id=str(user.id), keys_revoked=len(keys))
    return {"status": "deleted"}


async def _audit(
    session: AsyncSession,
    actor: User,
    request: Request,
    *,
    action: str,
    target_type: str,
    metadata: dict[str, Any] | None = None,
) -> None:
    now = datetime.now(UTC)
    session.add(
        AuditLog(
            id=uuid.uuid4(),
            actor_id=actor.id,
            actor_type="user",
            action=action,
            target_type=target_type,
            target_id=str(actor.id),
            ip=client_ip(request),
            user_agent=request.headers.get("user-agent"),
            metadata_json=metadata or {},
            created_at=now,
            updated_at=now,
        )
    )
    await session.flush()


__all__ = ["router"]
