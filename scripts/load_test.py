#!/usr/bin/env python3
"""Concurrent load test for the gateway ``POST /v1/chat/completions`` endpoint.

Example::

    GATEWAY_API_KEY=sk_live_... python scripts/load_test.py \
        --base-url http://127.0.0.1:8000 --model gpt-4o-mini \
        --concurrency 20 --duration 60

The key is read from ``GATEWAY_API_KEY`` or ``--api-key``; never commit one.
The report prints throughput, latency percentiles and the status-code mix so a
run can be compared before and after a change.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import statistics
import time
from collections import Counter

import httpx


def _percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(fraction * (len(ordered) - 1)))))
    return ordered[index]


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default=os.environ.get("GATEWAY_BASE_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--api-key", default=os.environ.get("GATEWAY_API_KEY"))
    parser.add_argument("--model", default="gpt-4o-mini")
    parser.add_argument("--concurrency", type=int, default=10)
    parser.add_argument("--duration", type=float, default=30.0, help="seconds of sustained load")
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--prompt", default="Say hello in one short sentence.")
    parser.add_argument("--max-tokens", type=int, default=32)
    parser.add_argument("--stream", action="store_true", help="exercise the SSE path")
    return parser.parse_args()


async def _one(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    body: dict[str, object],
    stream: bool,
    latencies: list[float],
    statuses: Counter[str],
) -> None:
    started = time.perf_counter()
    try:
        if stream:
            async with client.stream("POST", url, headers=headers, json=body) as response:
                statuses[str(response.status_code)] += 1
                async for _ in response.aiter_lines():
                    pass
        else:
            response = await client.post(url, headers=headers, json=body)
            statuses[str(response.status_code)] += 1
    except httpx.HTTPError as exc:
        statuses[type(exc).__name__] += 1
    finally:
        latencies.append(time.perf_counter() - started)


async def _worker(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    body: dict[str, object],
    stream: bool,
    deadline: float,
    latencies: list[float],
    statuses: Counter[str],
) -> int:
    sent = 0
    while time.perf_counter() < deadline:
        await _one(client, url, headers, body, stream, latencies, statuses)
        sent += 1
    return sent


async def _run(args: argparse.Namespace) -> int:
    if not args.api_key:
        raise SystemExit("Set GATEWAY_API_KEY or pass --api-key")
    url = args.base_url.rstrip("/") + "/v1/chat/completions"
    headers = {"Authorization": f"Bearer {args.api_key}"}
    body: dict[str, object] = {
        "model": args.model,
        "messages": [{"role": "user", "content": args.prompt}],
        "stream": args.stream,
    }
    if not args.stream:
        body["max_tokens"] = args.max_tokens

    latencies: list[float] = []
    statuses: Counter[str] = Counter()
    deadline = time.perf_counter() + args.duration
    async with httpx.AsyncClient(timeout=args.timeout) as client:
        started = time.perf_counter()
        sent = await asyncio.gather(
            *(
                _worker(client, url, headers, body, args.stream, deadline, latencies, statuses)
                for _ in range(args.concurrency)
            )
        )
        elapsed = time.perf_counter() - started

    total = sum(sent)
    failures = sum(count for code, count in statuses.items() if not code.startswith("2"))
    print(f"requests:   {total} in {elapsed:.1f}s ({total / elapsed:.2f} rps)")
    print(f"concurrency:{args.concurrency}  model: {args.model}  stream: {args.stream}")
    print(f"failures:   {failures} ({failures / total:.2%})" if total else "failures:   n/a")
    print("statuses:   " + ", ".join(f"{code}={count}" for code, count in sorted(statuses.items())))
    if latencies:
        print(
            "latency (s): "
            f"p50={_percentile(latencies, 0.50):.3f} "
            f"p90={_percentile(latencies, 0.90):.3f} "
            f"p95={_percentile(latencies, 0.95):.3f} "
            f"p99={_percentile(latencies, 0.99):.3f} "
            f"mean={statistics.fmean(latencies):.3f}"
        )
    return 1 if failures else 0


def main() -> int:
    return asyncio.run(_run(_parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
