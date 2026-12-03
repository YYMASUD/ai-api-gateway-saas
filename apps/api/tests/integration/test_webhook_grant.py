"""Phase 5/6 PostgreSQL integration: verified webhook events grant once."""

from __future__ import annotations

import uuid
from datetime import UTC
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from worker_app.jobs.process_webhook import process_webhook

from app.db.models import CreditBalance, CreditLedger, Payment, User, WebhookEvent


def _payload(user_id: uuid.UUID, payment_id: uuid.UUID) -> dict[str, Any]:
    return {
        "data": {
            "object": {
                "id": "cs_integration_pack_10",
                "payment_intent": "pi_integration_pack_10",
                "payment_status": "paid",
                "currency": "usd",
                "amount_total": 1000,
                "client_reference_id": str(user_id),
                "metadata": {
                    "user_id": str(user_id),
                    "payment_id": str(payment_id),
                    "pack_id": "pack_10",
                    "credits": "10",
                },
            }
        }
    }


async def test_webhook_event_grants_credits_once_on_replay(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch
) -> None:
    """The worker's real DB path commits the grant and dedupes event replays."""
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://unused:unused@localhost/unused")
    import importlib

    worker_db = importlib.import_module("worker_app.db")
    monkeypatch.setattr(worker_db, "get_session_factory", lambda: session_factory)

    user_id = uuid.uuid4()
    payment_id = uuid.uuid4()
    event_id = uuid.uuid4()
    async with session_factory() as session:
        user = User(id=user_id, email=f"webhook-{user_id}@example.test")
        payment = Payment(
            id=payment_id,
            user_id=user_id,
            stripe_session_id="cs_integration_pack_10",
            amount_cents=1000,
            credits_granted=0,
            status="pending",
            currency="usd",
        )
        event = WebhookEvent(
            id=event_id,
            stripe_event_id=f"evt_{event_id.hex}",
            type="checkout.session.completed",
            payload=_payload(user_id, payment_id),
        )
        # No ORM relationships link these rows, so SQLAlchemy would batch the
        # inserts in table order and hit the payments -> users foreign key
        # first. Flush the user so the parent row exists before its children.
        session.add(user)
        await session.flush()
        session.add_all([payment, event])
        await session.commit()

    first = await process_webhook({}, event_id=str(event_id))
    second = await process_webhook({}, event_id=str(event_id))
    assert first["status"] == "processed"
    assert first["amount_microcredits"] == 10_000_000
    assert second["status"] == "already_processed"

    async with session_factory() as session:
        balance = (
            await session.execute(select(CreditBalance).where(CreditBalance.user_id == user_id))
        ).scalar_one()
        ledger = (
            (
                await session.execute(
                    select(CreditLedger).where(
                        CreditLedger.user_id == user_id,
                        CreditLedger.idempotency_key == "stripe:cs_integration_pack_10",
                    )
                )
            )
            .scalars()
            .all()
        )
        stored_payment = (
            await session.execute(select(Payment).where(Payment.id == payment_id))
        ).scalar_one()
        stored_event = (
            await session.execute(select(WebhookEvent).where(WebhookEvent.id == event_id))
        ).scalar_one()

    assert balance.balance == 10_000_000
    assert balance.reserved == 0
    assert len(ledger) == 1 and ledger[0].amount_microcredits == 10_000_000
    assert stored_payment.status == "completed"
    assert stored_payment.credits_granted == 10_000_000
    assert stored_event.processed_at is not None
    assert stored_event.processed_at.tzinfo == UTC
