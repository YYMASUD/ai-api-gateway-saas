"""Email delivery job (Phase 6, Resend-backed).

The recipient address is always resolved **server-side** from the user's id —
never trusted from the caller or the job payload. Email addresses and rendered
content are never logged. Delivery is guarded by a Redis ``SET NX EX 86400``
idempotency key, so a retried job does not send twice. If Redis is unavailable,
the job logs the dedupe gap and attempts delivery; Resend's idempotency key is
also supplied. Blank provider configuration returns ``skipped`` without
claiming the Redis key, so local development works without secrets.
"""

from __future__ import annotations

import uuid
from typing import Any

import structlog
from app.db.models import User  # type: ignore[import-untyped]
from sqlalchemy import select

from worker_app.config import WorkerSettings
from worker_app.db import session_scope
from worker_app.services.email import EmailResult, EmailSender, ResendEmailSender
from worker_app.services.templates import render_email

logger = structlog.get_logger(__name__)

EMAIL_IDEMPOTENCY_TTL_SECONDS = 24 * 3600


async def _recipient_email(recipient_id: str) -> str | None:
    """Resolve the address server-side from the user record."""
    parsed = _parse_uuid(recipient_id)
    if parsed is None:
        return None
    async with session_scope() as session:
        result = await session.execute(
            select(User.email).where(User.id == parsed, User.status == "active")
        )
        return result.scalar_one_or_none()


def _parse_uuid(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(value)
    except (ValueError, AttributeError, TypeError):
        return None


async def send_email(
    ctx: dict[str, Any],
    *,
    template: str,
    recipient_id: str,
    idempotency_key: str,
    amount_microcredits: int | None = None,
    email_sender: EmailSender | None = None,
) -> dict[str, Any]:
    """Deliver an allow-listed template to an existing user exactly once."""
    settings = WorkerSettings()  # type: ignore[call-arg]  # read from env.
    redis_client = ctx.get("redis") if isinstance(ctx, dict) else None
    sender = email_sender or ResendEmailSender.from_settings(settings)

    dedupe_key = f"email:{idempotency_key}"
    # Do not claim idempotency for a delivery that cannot be attempted yet;
    # local/CI runs remain safely retryable after provider configuration.
    if isinstance(sender, ResendEmailSender) and not sender.configured:
        return {
            "status": "skipped",
            "job": "send_email",
            "reason": "email_not_configured",
        }
    dedupe_claimed = False
    if redis_client is not None:
        try:
            dedupe_claimed = bool(
                await redis_client.set(dedupe_key, b"1", ex=EMAIL_IDEMPOTENCY_TTL_SECONDS, nx=True)
            )
            if not dedupe_claimed:
                logger.info("email_deduped", template=template, recipient_id="opaque")
                return {"status": "skipped", "job": "send_email", "reason": "already_sent"}
        except Exception as exc:
            logger.warning("email_dedupe_failed", error_type=type(exc).__name__)
    else:
        logger.warning("email_no_redis_dedupe", template=template)

    recipient = await _recipient_email(recipient_id)
    if recipient is None:
        if dedupe_claimed and redis_client is not None:
            await redis_client.delete(dedupe_key)
        logger.info("email_recipient_not_found", recipient_id="opaque")
        return {"status": "skipped", "job": "send_email", "reason": "recipient_not_found"}

    try:
        rendered = render_email(template, amount_microcredits=amount_microcredits)
    except ValueError:
        if dedupe_claimed and redis_client is not None:
            await redis_client.delete(dedupe_key)
        return {"status": "skipped", "job": "send_email", "reason": "unknown_template"}

    try:
        result: EmailResult = await sender.send(
            to=recipient,
            subject=rendered.subject,
            text=rendered.text,
            idempotency_key=dedupe_key,
        )
    except Exception as exc:
        # Provider failure: release the dedupe key so a retry can resend.
        if redis_client is not None:
            try:
                await redis_client.delete(dedupe_key)
            except Exception:
                pass
        logger.warning("email_delivery_failed", template=template, error_type=type(exc).__name__)
        raise

    logger.info("email_delivery", template=template, status=result.status, detail=result.detail)
    return {
        "status": result.status,
        "job": "send_email",
        "reason": result.detail,
    }


__all__ = ["EMAIL_IDEMPOTENCY_TTL_SECONDS", "send_email"]
