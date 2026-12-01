"""Hourly low-credit alert job (Phase 6).

Finds users whose *available* credits (balance - reserved) fell below the
configured threshold and sends them a ``low_credit`` email at most once per
user per 24 hours. A Redis marker (``lowcredit:<user_id>``, 24h TTL) is
written after successful delivery. If Redis is unavailable, the job skips
sending rather than risking duplicate alerts.
"""

from __future__ import annotations

import uuid
from typing import Any

import structlog
from app.db.models import CreditBalance, User  # type: ignore[import-untyped]
from sqlalchemy import select

from worker_app.config import WorkerSettings
from worker_app.db import session_scope
from worker_app.jobs.send_email import send_email
from worker_app.services.email import EmailSender, ResendEmailSender

logger = structlog.get_logger(__name__)

DEDUPE_TTL_SECONDS = 24 * 3600


def low_balance_statement(threshold: int, after_user_id: uuid.UUID | None = None) -> Any:
    """One keyset page of users whose available credits are below threshold."""
    statement = select(
        CreditBalance.user_id,
        (CreditBalance.balance - CreditBalance.reserved).label("available_microcredits"),
    ).where((CreditBalance.balance - CreditBalance.reserved) < threshold)
    if after_user_id is not None:
        statement = statement.where(CreditBalance.user_id > after_user_id)
    return statement.order_by(CreditBalance.user_id)


def _dedupe_key(user_id: uuid.UUID) -> str:
    return f"lowcredit:{user_id}"


async def low_credit_alerts(
    ctx: dict[str, Any],
    *,
    threshold_microcredits: int | None = None,
    email_sender: EmailSender | None = None,
) -> dict[str, Any]:
    """Alert users whose available credits are below the threshold."""
    settings = WorkerSettings()  # type: ignore[call-arg]  # read from env.
    threshold = (
        threshold_microcredits
        if threshold_microcredits is not None
        else settings.low_credit_threshold_microcredits
    )
    if threshold <= 0:
        return {"status": "ok", "job": "low_credit_alerts", "alerts": 0}

    redis_client = ctx.get("redis") if isinstance(ctx, dict) else None
    sender = email_sender or ResendEmailSender.from_settings(settings)
    if isinstance(sender, ResendEmailSender) and not sender.configured:
        return {"status": "ok", "job": "low_credit_alerts", "alerts": 0}

    alerts = 0
    last_user_id: uuid.UUID | None = None
    batch_size = settings.low_credit_batch_size
    while True:
        async with session_scope() as session:
            page = list(
                (
                    await session.execute(
                        low_balance_statement(threshold, last_user_id).limit(batch_size)
                    )
                ).all()
            )
            if not page:
                break
            ids = [row.user_id for row in page]
            user_statement = select(User).where(User.id.in_(ids), User.status == "active")
            users = (await session.execute(user_statement)).scalars().all()
            users_by_id = {user.id: user for user in users}

        for row in page:
            user = users_by_id.get(row.user_id)
            if user is None:
                continue  # suspended/deleted users are not emailed.
            if redis_client is None:
                logger.warning("low_credit_redis_unavailable", user_id=str(row.user_id))
                continue
            try:
                if await redis_client.get(_dedupe_key(row.user_id)):
                    continue
            except Exception as exc:
                logger.warning(
                    "low_credit_dedupe_failed",
                    user_id=str(row.user_id),
                    error_type=type(exc).__name__,
                )
                continue

            result = await send_email(
                ctx,
                template="low_credit",
                recipient_id=str(user.id),
                idempotency_key=f"lowcredit:{user.id}",
                amount_microcredits=row.available_microcredits,
                email_sender=sender,
            )
            if result.get("status") == "sent":
                try:
                    await redis_client.set(
                        _dedupe_key(row.user_id), b"1", ex=DEDUPE_TTL_SECONDS, nx=True
                    )
                except Exception as exc:
                    logger.warning(
                        "low_credit_dedupe_store_failed",
                        user_id=str(row.user_id),
                        error_type=type(exc).__name__,
                    )
                alerts += 1
                logger.info("low_credit_email_sent", user_id=str(row.user_id))
        last_user_id = page[-1].user_id

    return {"status": "ok", "job": "low_credit_alerts", "alerts": alerts}


__all__ = ["DEDUPE_TTL_SECONDS", "low_balance_statement", "low_credit_alerts"]
