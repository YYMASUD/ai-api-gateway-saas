"""Structured alerts plus an optional JSON webhook.

Alerts always go to the redacting JSON log. If ``ALERT_WEBHOOK_URL`` is set, a
small JSON document is POSTed to it. Webhook failures are logged and never fail
the calling job. Alert details must stay payload-free: counts, statuses, and at
most a capped list of opaque user ids.
"""

from __future__ import annotations

from typing import Any

import httpx
import structlog

logger = structlog.get_logger(__name__)


async def emit_alert(
    *,
    alert_type: str,
    severity: str,
    details: dict[str, Any],
    webhook_url: str = "",
    client: httpx.AsyncClient | None = None,
) -> bool:
    """Log an alert and optionally POST it; returns True when delivered."""
    logger.warning("alert", alert_type=alert_type, severity=severity, **details)
    if not webhook_url.strip():
        return False

    payload = {"type": alert_type, "severity": severity, "details": details}
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=2.0))
    try:
        response = await http.post(webhook_url, json=payload)
        if response.status_code >= 400:
            logger.warning("alert_webhook_failed", status=response.status_code)
            return False
        return True
    except Exception as exc:
        logger.warning("alert_webhook_failed", error_type=type(exc).__name__)
        return False
    finally:
        if owns_client:
            await http.aclose()
