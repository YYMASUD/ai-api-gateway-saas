"""Release expired credit reservations (Phase 6).

Runs every minute. ``CreditService.release_expired`` already locks each
reservation row and is safe against a concurrent settle, so this job only owns
the session and the batch size.
"""

from __future__ import annotations

from typing import Any

import structlog
from app.services.credit_service import CreditService  # type: ignore[import-untyped]

from worker_app.config import WorkerSettings
from worker_app.db import session_scope

logger = structlog.get_logger(__name__)


async def expire_reservations(
    ctx: dict[str, Any], *, batch_size: int | None = None
) -> dict[str, Any]:
    """Release up to the configured batch size of expired holds."""
    del ctx
    settings = WorkerSettings()  # type: ignore[call-arg]  # read from env.
    limit = batch_size if batch_size is not None else settings.reservation_expiry_batch_size
    async with session_scope() as session:
        released = await CreditService(session).release_expired(session, limit=limit)
    if released:
        logger.info("reservations_expired", released=released)
    return {"status": "ok", "job": "expire_reservations", "released": released}


__all__ = ["expire_reservations"]
