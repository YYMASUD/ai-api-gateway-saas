"""Sentry and OpenTelemetry wiring (Phase 8).

Both integrations are optional:

* Sentry initialises only when ``SENTRY_DSN`` is set and always runs with
  ``send_default_pii=False`` plus a scrubbing hook that removes prompts,
  completions, credentials and customer identifiers.
* Tracing initialises only when ``OTLP_ENDPOINT`` is set and the optional
  ``tracing`` dependencies are installed (``pip install .[tracing]``). Without
  them the gateway logs a warning once and keeps running.

The request ID minted by ``RequestIDMiddleware`` is attached to the active span
so logs, traces and the ``X-Request-ID`` response header correlate.
"""

from __future__ import annotations

from collections.abc import MutableMapping
from typing import TYPE_CHECKING, Any

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp

from app.config import Settings
from app.core.logging import get_logger

if TYPE_CHECKING:  # pragma: no cover - typing only
    from sentry_sdk.types import Event, Hint

logger = get_logger(__name__)

# Header/field fragments whose values must never leave the process.
_SENSITIVE_FRAGMENTS = (
    "authorization",
    "cookie",
    "password",
    "secret",
    "token",
    "api_key",
    "apikey",
    "prompt",
    "completion",
    "messages",
    "content",
    "stripe",
    "payload",
)

_REDACTED = "[redacted]"


def _is_sensitive(key: str) -> bool:
    lowered = key.lower()
    return any(fragment in lowered for fragment in _SENSITIVE_FRAGMENTS)


def scrub_mapping(values: MutableMapping[str, Any]) -> None:
    """Redact sensitive values in place (headers, extra, request bodies)."""
    for key in list(values.keys()):
        if _is_sensitive(str(key)):
            values[key] = _REDACTED


def scrub_event(event: Event, hint: Hint) -> Event | None:
    """Sentry ``before_send`` hook that strips PII before an event is sent.

    Prompts, completions and credentials are never stored by the gateway, but a
    stray exception payload could carry them, so the hook is defensive.
    """
    request = event.get("request")
    if isinstance(request, dict):
        for key in ("data", "cookies", "query_string"):
            if request.get(key):
                request[key] = _REDACTED
        headers = request.get("headers")
        if isinstance(headers, dict):
            scrub_mapping(headers)
    user = event.get("user")
    if isinstance(user, dict):
        # Keep the opaque user id for correlation; drop identifiers and network
        # details.
        for key in ("email", "username", "ip_address", "name"):
            if key in user:
                user[key] = _REDACTED
    for key in ("extra", "tags"):
        value = event.get(key)
        if isinstance(value, dict):
            scrub_mapping(value)
    breadcrumbs = event.get("breadcrumbs")
    if isinstance(breadcrumbs, dict):
        for item in breadcrumbs.get("values", []) or []:
            if isinstance(item, dict):
                if isinstance(item.get("data"), dict):
                    scrub_mapping(item["data"])
                if isinstance(item.get("message"), str) and _is_sensitive(item["message"]):
                    item["message"] = _REDACTED
    return event


def init_sentry(settings: Settings) -> None:
    """Initialise Sentry when a DSN is configured; never raises."""
    if not settings.sentry_dsn:
        return
    try:
        import sentry_sdk
    except ImportError:  # pragma: no cover - dependency is a hard requirement
        logger.warning("sentry_sdk_missing")
        return
    try:
        sentry_sdk.init(
            dsn=settings.sentry_dsn,
            environment=settings.environment,
            release="ai-api-gateway@0.1.0",
            send_default_pii=False,
            traces_sample_rate=settings.sentry_traces_sample_rate,
            before_send=scrub_event,
            before_send_transaction=scrub_event,
            max_request_body_size="never",
        )
        logger.info("sentry_initialised", environment=settings.environment)
    except Exception as exc:
        logger.warning("sentry_init_failed", error=type(exc).__name__)


class TracingRequestIDMiddleware(BaseHTTPMiddleware):
    """Attach the gateway request ID to the active span."""

    def __init__(self, app: ASGIApp) -> None:
        super().__init__(app)

    async def dispatch(self, request: Request, call_next: Any) -> Response:
        request_id = getattr(request.state, "request_id", None)
        if request_id:
            try:
                from opentelemetry import trace

                span = trace.get_current_span()
                if span.is_recording():
                    span.set_attribute("gateway.request_id", request_id)
            except Exception:  # pragma: no cover - tracing is optional
                pass
        return await call_next(request)


def init_tracing(app: Any, settings: Settings) -> bool:
    """Enable OTLP tracing when configured. Returns True when active."""
    if not settings.otel_exporter_otlp_endpoint:
        return False
    try:
        from opentelemetry import trace
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
        from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
        from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError:
        logger.warning(
            "tracing_dependencies_missing",
            hint="install the 'tracing' extra or unset OTLP_ENDPOINT",
        )
        return False
    try:
        provider = TracerProvider(
            resource=Resource.create(
                {
                    "service.name": settings.otel_service_name,
                    "deployment.environment": settings.environment,
                }
            )
        )
        provider.add_span_processor(
            BatchSpanProcessor(
                OTLPSpanExporter(endpoint=f"{settings.otel_exporter_otlp_endpoint}/v1/traces")
            )
        )
        trace.set_tracer_provider(provider)
        FastAPIInstrumentor.instrument_app(app, excluded_urls="healthz,readyz,metrics")
        HTTPXClientInstrumentor().instrument()
        SQLAlchemyInstrumentor().instrument()
        logger.info("tracing_initialised", endpoint=settings.otel_exporter_otlp_endpoint)
        return True
    except Exception as exc:  # pragma: no cover - provider setup failure
        logger.warning("tracing_init_failed", error=type(exc).__name__)
        return False


def init_observability(app: Any, settings: Settings) -> None:
    init_sentry(settings)
    init_tracing(app, settings)


__all__ = [
    "TracingRequestIDMiddleware",
    "init_observability",
    "init_sentry",
    "init_tracing",
    "scrub_event",
    "scrub_mapping",
]
