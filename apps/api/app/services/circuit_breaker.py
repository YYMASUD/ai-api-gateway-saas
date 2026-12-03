"""Platform-wide daily spend circuit breaker (Phase 7).

The breaker pauses new inference when settled spend for the current UTC day
reaches ``GLOBAL_DAILY_SPEND_CAP_MICROCREDS``. Spend is read from
``usage_events`` so the value is derived from the accounting record rather than
a separately maintained counter.

An operator reset stores a baseline in Redis: the allowance restarts from that
baseline without deleting accounting history. The check fails **open** on
database errors, consistent with the rate limiter, because a monitoring outage
must not take the gateway down.

All amounts are integer microcredits.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from fastapi import Request
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import request_settings
from app.core.errors import GlobalSpendCapExceededError, ServiceUnavailableError
from app.core.logging import get_logger
from app.db.models import UsageEvent
from app.db.session import database_state

logger = get_logger(__name__)

BASELINE_KEY_PREFIX = "gateway:circuit_breaker:baseline:"
# Baselines only matter for the day they were written; 48h covers UTC-day drift.
BASELINE_TTL_SECONDS = 2 * 86400


class SpendReader(Protocol):
    """Reads settled spend for a UTC day."""

    async def daily_spend(self, day_start: datetime) -> int: ...


class SQLSpendReader:
    """Spend reader backed by ``usage_events`` on a caller-owned session."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def daily_spend(self, day_start: datetime) -> int:
        result = await self._session.execute(
            select(func.coalesce(func.sum(UsageEvent.cost_microcredits), 0)).where(
                UsageEvent.created_at >= day_start
            )
        )
        return int(result.scalar_one() or 0)


@dataclass(frozen=True)
class BreakerStatus:
    """Snapshot of the breaker for the current UTC day."""

    day: str
    spent_microcredits: int
    baseline_microcredits: int
    cap_microcredits: int
    tripped: bool

    @property
    def chargeable_microcredits(self) -> int:
        return max(0, self.spent_microcredits - self.baseline_microcredits)

    @property
    def remaining_microcredits(self) -> int | None:
        if self.cap_microcredits <= 0:
            return None
        return max(0, self.cap_microcredits - self.chargeable_microcredits)

    def as_dict(self) -> dict[str, object]:
        return {
            "day": self.day,
            "spent_microcredits": self.spent_microcredits,
            "baseline_microcredits": self.baseline_microcredits,
            "cap_microcredits": self.cap_microcredits,
            "remaining_microcredits": self.remaining_microcredits,
            "tripped": self.tripped,
        }


def utc_day_bounds(now: datetime) -> tuple[datetime, str]:
    """Return the start of the UTC day and its ``YYYY-MM-DD`` key."""
    start = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    return start, start.date().isoformat()


class CircuitBreakerService:
    """Evaluate and reset the daily spend breaker."""

    def __init__(
        self,
        reader: SpendReader,
        *,
        cap_microcredits: int,
        redis: Redis | None = None,
        clock: datetime | None = None,
    ) -> None:
        if cap_microcredits < 0:
            raise ValueError("cap_microcredits must be >= 0")
        self._reader = reader
        self._cap = int(cap_microcredits)
        self._redis = redis
        self._clock = clock

    def _now(self) -> datetime:
        return self._clock or datetime.now(UTC)

    async def status(self) -> BreakerStatus:
        now = self._now()
        day_start, day = utc_day_bounds(now)
        spent = await self._reader.daily_spend(day_start)
        baseline = await self._read_baseline(day)
        if baseline > spent:
            # A stale baseline (for example after a restore) must not silently
            # raise the effective cap.
            baseline = 0
        tripped = self._cap > 0 and (spent - baseline) >= self._cap
        return BreakerStatus(
            day=day,
            spent_microcredits=spent,
            baseline_microcredits=baseline,
            cap_microcredits=self._cap,
            tripped=tripped,
        )

    async def ensure_closed(self) -> BreakerStatus:
        """Raise when the breaker is open; return the status otherwise."""
        status = await self.status()
        _publish_state(status)
        if status.tripped:
            raise GlobalSpendCapExceededError(
                "Gateway inference is paused by the platform spend circuit breaker"
            )
        return status

    async def reset(self) -> BreakerStatus:
        """Acknowledge spend so far and grant a fresh daily allowance."""
        if self._redis is None:
            raise ServiceUnavailableError("Circuit breaker reset requires Redis")
        current = await self.status()
        key = BASELINE_KEY_PREFIX + current.day
        await self._redis.set(key, current.spent_microcredits, ex=BASELINE_TTL_SECONDS)
        logger.warning(
            "circuit_breaker_reset",
            day=current.day,
            baseline_microcredits=current.spent_microcredits,
        )
        reset_status = await self.status()
        _publish_state(reset_status)
        return reset_status

    async def _read_baseline(self, day: str) -> int:
        if self._redis is None:
            return 0
        try:
            raw = await self._redis.get(BASELINE_KEY_PREFIX + day)
        except Exception as exc:  # pragma: no cover - redis outage path
            logger.warning("circuit_breaker_baseline_read_failed", error=type(exc).__name__)
            return 0
        try:
            return max(0, int(raw or 0))
        except (TypeError, ValueError):
            return 0


def _publish_state(status: BreakerStatus) -> None:
    """Mirror the breaker state into the Prometheus gauge (best effort)."""
    try:
        from app.core.metrics import CIRCUIT_BREAKER_OPEN

        CIRCUIT_BREAKER_OPEN.set(1 if status.tripped else 0)
    except Exception:  # pragma: no cover - metrics are optional in some tests
        return


def build_breaker(
    session: AsyncSession,
    *,
    cap_microcredits: int,
    redis: Redis | None = None,
) -> CircuitBreakerService:
    return CircuitBreakerService(
        SQLSpendReader(session), cap_microcredits=cap_microcredits, redis=redis
    )


async def global_spend_guard(request: Request) -> None:
    """FastAPI dependency: refuse inference while the breaker is open.

    Mounted on the ``/v1`` router only, so dashboards, billing and health
    probes stay available while inference is paused.
    """
    settings = request_settings(request)
    cap = settings.global_daily_spend_cap_microcredits
    if cap <= 0:
        return
    factory = database_state.session_factory
    if factory is None:  # pragma: no cover - lifespan always initialises it
        return
    redis: Redis | None = getattr(request.app.state, "redis", None)
    try:
        async with factory() as session:
            breaker = build_breaker(session, cap_microcredits=cap, redis=redis)
            await breaker.ensure_closed()
    except GlobalSpendCapExceededError:
        raise
    except Exception as exc:
        logger.warning("circuit_breaker_check_failed", error=type(exc).__name__)


__all__ = [
    "BASELINE_KEY_PREFIX",
    "BreakerStatus",
    "CircuitBreakerService",
    "SQLSpendReader",
    "SpendReader",
    "build_breaker",
    "global_spend_guard",
    "utc_day_bounds",
]
