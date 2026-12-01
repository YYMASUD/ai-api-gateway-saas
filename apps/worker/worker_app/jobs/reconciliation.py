"""Daily read-only reconciliation (Phase 6).

Compares the materialised wallet against the append-only ledger, open
reservations against ``reserved``, completed payments against their credit
grants, and daily settled costs against usage costs. It NEVER writes balances,
ledger rows, payments, or usage rows; mismatches are reported and alerted.

Invariant checked: ``balance == SUM(credit_ledger.amount_microcredits)`` and
``reserved == SUM(open credit_reservations.amount_microcredits)``.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from app.db.models import (  # type: ignore[import-untyped]
    CreditBalance,
    CreditLedger,
    CreditReservation,
    Payment,
    UsageEvent,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from worker_app.config import WorkerSettings
from worker_app.db import session_scope
from worker_app.services.alerts import emit_alert

logger = structlog.get_logger(__name__)

_MAX_EXAMPLES = 10


def balance_drift_statement(user_ids: Sequence[Any] | None = None) -> Any:
    """Compare stored balance/reserved with ledger and open-reservation sums."""
    ledger_sum = (
        select(
            CreditLedger.user_id.label("user_id"),
            func.coalesce(func.sum(CreditLedger.amount_microcredits), 0).label("ledger_total"),
        )
        .group_by(CreditLedger.user_id)
        .subquery()
    )
    reservation_sum = (
        select(
            CreditReservation.user_id.label("user_id"),
            func.coalesce(func.sum(CreditReservation.amount_microcredits), 0).label(
                "open_reserved"
            ),
        )
        .where(CreditReservation.status == "open")
        .group_by(CreditReservation.user_id)
        .subquery()
    )
    statement = (
        select(
            CreditBalance.user_id,
            CreditBalance.balance,
            CreditBalance.reserved,
            func.coalesce(ledger_sum.c.ledger_total, 0).label("ledger_total"),
            func.coalesce(reservation_sum.c.open_reserved, 0).label("open_reserved"),
        )
        .outerjoin(ledger_sum, ledger_sum.c.user_id == CreditBalance.user_id)
        .outerjoin(reservation_sum, reservation_sum.c.user_id == CreditBalance.user_id)
        .order_by(CreditBalance.user_id)
    )
    if user_ids is not None:
        statement = statement.where(CreditBalance.user_id.in_(list(user_ids)))
    return statement


async def _check_balances(
    session: AsyncSession, batch_size: int
) -> tuple[int, list[dict[str, Any]]]:
    checked = 0
    mismatches: list[dict[str, Any]] = []
    last_user_id: uuid.UUID | None = None
    while True:
        statement = balance_drift_statement()
        if last_user_id is not None:
            statement = statement.where(CreditBalance.user_id > last_user_id)
        statement = statement.order_by(CreditBalance.user_id).limit(batch_size)
        rows = list((await session.execute(statement)).all())
        if not rows:
            break
        for row in rows:
            checked += 1
            if int(row.balance) != int(row.ledger_total) or int(row.reserved) != int(
                row.open_reserved
            ):
                mismatches.append(
                    {
                        "user_id": str(row.user_id),
                        "balance": int(row.balance),
                        "expected_balance": int(row.ledger_total),
                        "reserved": int(row.reserved),
                        "expected_reserved": int(row.open_reserved),
                    }
                )
        last_user_id = rows[-1].user_id
    return checked, mismatches


async def _check_payments(session: AsyncSession) -> list[dict[str, Any]]:
    """Completed payments that granted nothing (possible stranded purchase)."""
    statement = select(Payment.id, Payment.user_id).where(
        Payment.status == "completed", Payment.credits_granted == 0
    )
    rows = (await session.execute(statement)).all()
    return [{"payment_id": str(row.id), "user_id": str(row.user_id)} for row in rows]


async def _check_usage_totals(session: AsyncSession, day: datetime) -> dict[str, int]:
    """Compare settled ledger debits with usage-event costs for one UTC day."""
    day_start = day.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + timedelta(days=1)
    usage_total = (
        await session.execute(
            select(func.coalesce(func.sum(UsageEvent.cost_microcredits), 0)).where(
                UsageEvent.created_at >= day_start, UsageEvent.created_at < day_end
            )
        )
    ).scalar_one()
    settled_total = (
        await session.execute(
            select(func.coalesce(func.sum(-CreditLedger.amount_microcredits), 0)).where(
                CreditLedger.type == "settlement",
                CreditLedger.created_at >= day_start,
                CreditLedger.created_at < day_end,
            )
        )
    ).scalar_one()
    return {
        "usage_cost_microcredits": int(usage_total),
        "settled_cost_microcredits": int(settled_total),
        "delta_microcredits": int(settled_total) - int(usage_total),
    }


async def reconciliation(
    ctx: dict[str, Any], *, run_id: str | None = None, day: str | None = None
) -> dict[str, Any]:
    """Run the read-only consistency checks and emit one alert summary."""
    del ctx
    settings = WorkerSettings()  # type: ignore[call-arg]  # read from env.
    batch_size = settings.reconciliation_batch_size
    target_day = datetime.fromisoformat(day.replace("Z", "+00:00")) if day else datetime.now(UTC)
    if target_day.tzinfo is None:
        target_day = target_day.replace(tzinfo=UTC)

    async with session_scope() as session:
        users_checked, balance_mismatches = await _check_balances(session, batch_size)
        payment_suspects = await _check_payments(session)
        usage_delta = await _check_usage_totals(session, target_day)

    mismatch_count = len(balance_mismatches)
    total_issues = mismatch_count + len(payment_suspects)
    details: dict[str, Any] = {
        "run_id": run_id,
        "users_checked": users_checked,
        "mismatch_count": mismatch_count,
        "payment_suspect_count": len(payment_suspects),
        "usage_delta_microcredits": usage_delta["delta_microcredits"],
        "examples": [m["user_id"] for m in balance_mismatches[:_MAX_EXAMPLES]],
    }
    if total_issues or usage_delta["delta_microcredits"]:
        await emit_alert(
            alert_type="reconciliation_mismatch",
            severity="warning",
            details=details,
            webhook_url=settings.alert_webhook_url,
        )
    else:
        logger.info("reconciliation_clean", users_checked=users_checked)

    return {
        "status": "ok",
        "job": "reconciliation",
        "users_checked": users_checked,
        "mismatches": mismatch_count,
        "payments_suspect": len(payment_suspects),
        "usage_delta": usage_delta["delta_microcredits"],
    }


__all__ = ["balance_drift_statement", "reconciliation"]
