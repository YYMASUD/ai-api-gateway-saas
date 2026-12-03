"""Prometheus metrics for the gateway (Phase 8).

One module owns every collector so names, labels and buckets stay consistent.
When ``PROMETHEUS_MULTIPROC_DIR`` is set (uvicorn ``--workers`` > 1) the
multiprocess collector aggregates the per-worker mmap files at scrape time.

Label cardinality is bounded: ``route`` is the FastAPI route template, never the
raw path, and ``model`` is the allowlisted model id.
"""

from __future__ import annotations

import os
import time
from collections.abc import Awaitable, Callable

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    REGISTRY,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
    multiprocess,
)
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp

_LATENCY_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0)

HTTP_REQUESTS = Counter(
    "gateway_http_requests_total",
    "HTTP requests handled by the gateway.",
    ["method", "route", "status"],
)

HTTP_LATENCY = Histogram(
    "gateway_http_request_duration_seconds",
    "HTTP request latency by route.",
    ["method", "route"],
    buckets=_LATENCY_BUCKETS,
)

CHAT_REQUESTS = Counter(
    "gateway_chat_requests_total",
    "Chat completion requests by model and outcome.",
    ["model", "status"],
)

CHAT_LATENCY = Histogram(
    "gateway_chat_request_duration_seconds",
    "Chat completion latency by model and outcome.",
    ["model", "status"],
    buckets=_LATENCY_BUCKETS,
)

UPSTREAM_ERRORS = Counter(
    "gateway_upstream_errors_total",
    "Upstream (LiteLLM/provider) failures by model and error code.",
    ["model", "error_code"],
)

CREDITS_RESERVED = Counter(
    "gateway_credits_reserved_microcredits_total",
    "Microcredits reserved for inference.",
    ["model"],
)

CREDITS_SETTLED = Counter(
    "gateway_credits_settled_microcredits_total",
    "Microcredits settled (actually charged) for inference.",
    ["model"],
)

RATE_LIMIT_HITS = Counter(
    "gateway_rate_limit_hits_total",
    "Rate-limit rejections by scope (requests or concurrency).",
    ["scope"],
)

WEBHOOK_FAILURES = Counter(
    "gateway_webhook_failures_total",
    "Webhook processing failures by event type and reason.",
    ["event_type", "reason"],
)

QUEUE_DEPTH = Gauge(
    "gateway_queue_depth",
    "Pending ARQ jobs.",
    ["queue"],
    multiprocess_mode="livesum",
)

CIRCUIT_BREAKER_OPEN = Gauge(
    "gateway_circuit_breaker_open",
    "1 when the global daily spend circuit breaker is open.",
    multiprocess_mode="max",
)

RECONCILIATION_MISMATCHES = Gauge(
    "gateway_reconciliation_mismatches",
    "Users whose wallet balance differs from the ledger sum at the last reconciliation.",
    ["kind"],
    multiprocess_mode="max",
)


def _route_template(request: Request) -> str:
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    return path or "unmatched"


class PrometheusMiddleware(BaseHTTPMiddleware):
    """Record request counts and latency for every non-metrics route."""

    def __init__(self, app: ASGIApp) -> None:
        super().__init__(app)

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        if request.url.path == "/metrics":
            return await call_next(request)
        started = time.perf_counter()
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
            return response
        finally:
            route = _route_template(request)
            HTTP_LATENCY.labels(request.method, route).observe(time.perf_counter() - started)
            HTTP_REQUESTS.labels(request.method, route, str(status_code)).inc()


def metrics_registry() -> CollectorRegistry | None:
    """Registry to render, or None when dependency is present but unused."""
    return REGISTRY


def render_metrics() -> bytes:
    """Render the exposition format, aggregating workers when configured."""
    directory = os.environ.get("PROMETHEUS_MULTIPROC_DIR", "").strip()
    if not directory:
        return generate_latest(REGISTRY)
    registry = CollectorRegistry()
    multiprocess.MultiProcessCollector(registry, path=directory)
    return generate_latest(registry)


def metrics_content_type() -> str:
    return CONTENT_TYPE_LATEST


__all__ = [
    "CHAT_LATENCY",
    "CHAT_REQUESTS",
    "CIRCUIT_BREAKER_OPEN",
    "CREDITS_RESERVED",
    "CREDITS_SETTLED",
    "HTTP_LATENCY",
    "HTTP_REQUESTS",
    "QUEUE_DEPTH",
    "RATE_LIMIT_HITS",
    "RECONCILIATION_MISMATCHES",
    "UPSTREAM_ERRORS",
    "WEBHOOK_FAILURES",
    "PrometheusMiddleware",
    "metrics_content_type",
    "render_metrics",
]
