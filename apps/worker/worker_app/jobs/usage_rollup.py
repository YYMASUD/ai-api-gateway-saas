"""Hourly usage rollup into the derived ``usage_rollups`` table (Phase 6).

Aggregation happens in one SQL query (GROUP BY user, model) over a UTC window,
so the worker never loads raw usage rows and never touches prompt or completion
content -- only counts, tokens, and cost. The upsert is idempotent on
``(user_id, model, window_start)``, so a retried or overlapping run converges.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from app.db.models import UsageEvent, UsageRollup  # type: ignore[import-untyped]
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from worker_app.db import session_scope

logger = structlog.get_logger(__name__)


def _parse_window(value: str | None) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def previous_hour(now: datetime | None = None) -> tuple[datetime, datetime]:
    """Return the [start, end) of the last whole UTC hour."""
    current = (now or datetime.now(UTC)).astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    return current - timedelta(hours=1), current


def rollup_statement(window_start: datetime, window_end: datetime) -> Any:
    """Build the GROUP BY query (pure, so tests can compile it offline)."""
    return (
        select(
            UsageEvent.user_id.label("user_id"),
            UsageEvent.model.label("model"),
            func.count().label("request_count"),
            func.count().filter(UsageEvent.status == "error").label("error_count"),
            func.coalesce(func.sum(UsageEvent.prompt_tokens), 0).label("prompt_tokens"),
            func.coalesce(func.sum(UsageEvent.completion_tokens), 0).label("completion_tokens"),
            func.coalesce(func.sum(UsageEvent.total_tokens), 0).label("total_tokens"),
            func.coalesce(func.sum(UsageEvent.cost_microcredits), 0).label("cost_microcredits"),
        )
        .where(UsageEvent.created_at >= window_start, UsageEvent.created_at < window_end)
        .group_by(UsageEvent.user_id, UsageEvent.model)
    )


async def _upsert_rows(
    session: AsyncSession, rows: list[dict[str, Any]], window_start: datetime, window_end: datetime
) -> int:
    if not rows:
        return 0
    values = [
        {
            **row,
            "window_start": window_start,
            "window_end": window_end,
        }
        for row in rows
    ]
    statement = pg_insert(UsageRollup).values(values)
    statement = statement.on_conflict_do_update(
        constraint="uq_usage_rollups_user_model_window",
        set_={
            "window_end": statement.excluded.window_end,
            "request_count": statement.excluded.request_count,
            "error_count": statement.excluded.error_count,
            "prompt_tokens": statement.excluded.prompt_tokens,
            "completion_tokens": statement.excluded.completion_tokens,
            "total_tokens": statement.excluded.total_tokens,
            "cost_microcredits": statement.excluded.cost_microcredits,
            "updated_at": func.now(),
        },
    )
    await session.execute(statement)
    return len(values)


async def usage_rollup(
    ctx: dict[str, Any],
    *,
    window_start: str | None = None,
    window_end: str | None = None,
) -> dict[str, Any]:
    """Aggregate the requested (default: previous) UTC hour into ``usage_rollups``."""
    del ctx
    start = _parse_window(window_start)
    end = _parse_window(window_end)
    if start is None or end is None:
        start, end = previous_hour()
    if end <= start:
        raise ValueError("window_end must be after window_start")

    async with session_scope() as session:
        result = await session.execute(rollup_statement(start, end))
        rows = [dict(row._mapping) for row in result]
        written = await _upsert_rows(session, rows, start, end)

    logger.info(
        "usage_rollup_complete",
        rows=written,
        window_start=start.isoformat(),
        window_end=end.isoformat(),
    )
    return {
        "status": "ok",
        "job": "usage_rollup",
        "rows": written,
        "window_start": start.isoformat(),
        "window_end": end.isoformat(),
    }


__all__ = ["previous_hour", "rollup_statement", "usage_rollup"]
