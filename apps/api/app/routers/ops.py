"""Private operations endpoints (Phase 8).

``/metrics`` is never part of the public API. A bearer token
(``METRICS_TOKEN``) is required when configured; in production the endpoint
returns 404 when no token is set so it cannot be scraped by the public by
accident.
"""

from __future__ import annotations

import hmac

from fastapi import APIRouter, Request, Response
from redis.asyncio import Redis

from app.config import Settings
from app.core.auth import request_settings
from app.core.logging import get_logger
from app.core.metrics import (
    QUEUE_DEPTH,
    RECONCILIATION_MISMATCHES,
    metrics_content_type,
    render_metrics,
)

logger = get_logger(__name__)

router = APIRouter(tags=["ops"])

ARQ_QUEUE_NAME = "arq:queue"
RECONCILIATION_KEY = "gateway:metrics:reconciliation_mismatches"


def _authorised(request: Request, settings: Settings) -> bool:
    token = settings.metrics_token.strip()
    if token:
        provided = request.headers.get("authorization", "")
        return hmac.compare_digest(provided, f"Bearer {token}")
    # No token configured: development and test only.
    return not settings.is_production


async def _refresh_gauges(request: Request) -> None:
    """Best effort: scrape-time gauges derived from Redis state."""
    redis: Redis | None = getattr(request.app.state, "redis", None)
    if redis is None:  # pragma: no cover - lifespan initialises it
        return
    try:
        QUEUE_DEPTH.labels(ARQ_QUEUE_NAME).set(int(await redis.zcard(ARQ_QUEUE_NAME)))
    except Exception as exc:
        logger.debug("queue_depth_scrape_failed", error=type(exc).__name__)
    try:
        raw = await redis.get(RECONCILIATION_KEY)
        RECONCILIATION_MISMATCHES.labels("balance").set(int(raw or 0))
    except Exception as exc:
        logger.debug("reconciliation_scrape_failed", error=type(exc).__name__)


@router.get("/metrics", include_in_schema=False)
async def metrics(request: Request) -> Response:
    settings: Settings = request_settings(request)
    if not _authorised(request, settings):
        # Return 404 rather than 403: an unauthenticated probe learns nothing.
        return Response(status_code=404)
    await _refresh_gauges(request)
    return Response(content=render_metrics(), media_type=metrics_content_type())


__all__ = ["ARQ_QUEUE_NAME", "RECONCILIATION_KEY", "router"]
