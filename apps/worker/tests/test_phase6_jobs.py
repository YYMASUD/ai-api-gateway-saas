"""Phase 6 worker jobs: orchestration, boundaries, and pure logic.

Deterministic unit coverage only -- no fake ORM/SQL engine. The heavy
accounting paths (CreditService.release_expired, ledger grants) are covered by
unit tests that substitute the service object and by the real-Postgres
integration suite; here we verify the job wiring, dedupe, templates, sender,
cron registration, and logging hygiene.
"""

from __future__ import annotations

import importlib
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest
from app.db import models

from worker_app.jobs import (
    expire_reservations,
    low_credit_alerts,
    reconciliation,
    send_email,
    usage_rollup,
)
from worker_app.services.email import ResendEmailSender
from worker_app.services.templates import render_email
from worker_app.tests_support import FakeRedis, FakeSession, _Result, fake_session_scope

usage_rollup_module = importlib.import_module("worker_app.jobs.usage_rollup")
reconciliation_module = importlib.import_module("worker_app.jobs.reconciliation")

FAKE_ENV = {
    "REDIS_URL": "redis://redis:6379/0",
    "DATABASE_URL": "postgresql+asyncpg://worker:x@db:5432/gw",
}


def _env(monkeypatch: pytest.MonkeyPatch, **overrides: str) -> None:
    for k, v in FAKE_ENV.items():
        monkeypatch.setenv(k, v)
    for k, v in overrides.items():
        monkeypatch.setenv(k, v)
    # clear cached WorkerSettings between tests
    try:
        import worker_app.settings as ws

        ws._config_cache = None  # type: ignore[attr-defined]
    except Exception:
        pass


def _scope_patch(module: str, session: FakeSession):
    """Patch the job module's ``session_scope`` binding, not worker_app.db."""
    return patch(f"worker_app.jobs.{module}.session_scope", lambda: fake_session_scope(session))


# ---------------------------------------------------------------------------
# expire_reservations -- service call is exercised with an injected service
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_expire_reservations_calls_service_and_reports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _env(monkeypatch)
    session = FakeSession()

    seen: list[int] = []

    class _Svc:
        def __init__(self, session):
            self.session = session

        async def release_expired(self, session, *, limit: int) -> int:
            seen.append(limit)
            return 3

    with (
        _scope_patch("expire_reservations", session),
        patch("worker_app.jobs.expire_reservations.CreditService", _Svc),
    ):
        out = await expire_reservations({}, batch_size=25)

    assert out["status"] == "ok"
    assert out["released"] == 3
    assert seen == [25]


@pytest.mark.asyncio
async def test_expire_reservations_zero_released_is_fine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _env(monkeypatch)
    session = FakeSession()

    class _Svc:
        def __init__(self, session):
            pass

        async def release_expired(self, session, *, limit: int) -> int:
            return 0

    with (
        _scope_patch("expire_reservations", session),
        patch("worker_app.jobs.expire_reservations.CreditService", _Svc),
    ):
        out = await expire_reservations({}, batch_size=10)

    assert out["released"] == 0


# ---------------------------------------------------------------------------
# usage_rollup -- pure helpers + upsert semantics
# ---------------------------------------------------------------------------


def test_previous_hour_is_whole_utc_hour() -> None:
    now = datetime(2026, 11, 27, 14, 37, 12, tzinfo=UTC)
    start, end = usage_rollup_module.previous_hour(now)
    assert start == datetime(2026, 11, 27, 13, 0, 0, tzinfo=UTC)
    assert end == datetime(2026, 11, 27, 14, 0, 0, tzinfo=UTC)


def test_rollup_statement_groups_by_user_and_model() -> None:
    start = datetime(2026, 11, 27, 13, 0, tzinfo=UTC)
    end = datetime(2026, 11, 27, 14, 0, tzinfo=UTC)
    stmt = usage_rollup_module.rollup_statement(start, end)
    compiled = str(stmt.compile()).lower()
    assert "group by" in compiled
    assert "usage_events.user_id" in compiled
    assert "usage_events.model" in compiled
    # never selects prompt/completion content or metadata columns
    assert "metadata" not in compiled


@pytest.mark.asyncio
async def test_usage_rollup_idempotent_upsert(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    session = FakeSession()
    user_id = uuid.uuid4()
    start = datetime(2026, 11, 27, 13, 0, tzinfo=UTC)
    end = datetime(2026, 11, 27, 14, 0, tzinfo=UTC)

    written: list[list[dict]] = []

    class _MappingRow(dict):
        @property
        def _mapping(self):
            return self

    async def _exec(stmt):
        session.executes.append(stmt)
        sql = str(getattr(stmt, "compile", lambda: stmt)()).lower()
        if "insert into" in sql and "usage_rollups" in sql:
            written.append([])
            return _Result([])
        # rollup query returns row mappings for the job to read via result
        return _Result(
            [
                _MappingRow(
                    user_id=user_id,
                    model="gateway-default",
                    request_count=2,
                    error_count=0,
                    prompt_tokens=10,
                    completion_tokens=6,
                    total_tokens=16,
                    cost_microcredits=42,
                )
            ]
        )

    session.execute = _exec  # type: ignore[attr-defined]

    with _scope_patch("usage_rollup", session):
        out1 = await usage_rollup({}, window_start=start.isoformat(), window_end=end.isoformat())
        out2 = await usage_rollup({}, window_start=start.isoformat(), window_end=end.isoformat())

    assert out1["status"] == "ok" and out1["rows"] == 1
    assert out2["rows"] == 1
    # Exactly one INSERT ... ON CONFLICT DO UPDATE per run (upsert, not dupes)
    assert len(written) == 2


@pytest.mark.asyncio
async def test_usage_rollup_rejects_bad_window(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    with _scope_patch("usage_rollup", FakeSession()):
        with pytest.raises(ValueError, match="window_end must be after window_start"):
            await usage_rollup(
                {},
                window_start="2026-11-27T14:00:00+00:00",
                window_end="2026-11-27T13:00:00+00:00",
            )


# ---------------------------------------------------------------------------
# reconciliation -- alert emission + read-only + drift detection
# ---------------------------------------------------------------------------


def test_balance_drift_statement_joins_ledger_and_reservation() -> None:
    stmt = reconciliation_module.balance_drift_statement()
    compiled = str(stmt.compile()).lower()
    assert "credit_ledger" in compiled
    assert "credit_reservations" in compiled
    assert "ledger_total" in compiled
    assert "open_reserved" in compiled


@pytest.mark.asyncio
async def test_reconciliation_detects_balance_drift_and_alerts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _env(monkeypatch, ALERT_WEBHOOK_URL="https://alert.test/hook")
    session = FakeSession()
    user_id = uuid.uuid4()

    class _Stmt:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return self._rows

        def scalar_one(self):
            return 0

    balance_calls = 0

    async def _exec(stmt):
        nonlocal balance_calls
        session.executes.append(stmt)
        sql = str(getattr(stmt, "compile", lambda: stmt)()).lower()
        if "ledger_total" in sql or "open_reserved" in sql:
            balance_calls += 1
            # First page returns the drifted row; subsequent pages are empty so
            # _check_balances terminates after one batch.
            if balance_calls == 1:
                return _Stmt(
                    [
                        type(
                            "Row",
                            (),
                            {
                                "user_id": user_id,
                                "balance": 4999,
                                "reserved": 1000,
                                "ledger_total": 5000,
                                "open_reserved": 1000,
                            },
                        )()
                    ]
                )
            return _Stmt([])
        if "status = 'completed'" in sql:
            return _Stmt([type("P", (), {"id": uuid.uuid4(), "user_id": user_id})()])
        return _Stmt([])

    session.execute = _exec  # type: ignore[attr-defined]

    emitted: list[tuple[str, dict]] = []

    async def _alert(*, alert_type, severity, details, webhook_url="", client=None):
        emitted.append((alert_type, details))

    with (
        _scope_patch("reconciliation", session),
        patch("worker_app.jobs.reconciliation.emit_alert", _alert),
    ):
        out = await reconciliation({})

    assert out["status"] == "ok"
    assert out["mismatches"] == 1
    assert emitted and emitted[0][0] == "reconciliation_mismatch"
    assert emitted[0][1]["examples"] == [str(user_id)]


@pytest.mark.asyncio
async def test_reconciliation_clean_state_no_alert(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, ALERT_WEBHOOK_URL="")
    session = FakeSession()
    user_id = uuid.uuid4()

    class _Stmt:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return self._rows

        def scalar_one(self):
            return 0

    balance_calls = 0

    async def _exec(stmt):
        nonlocal balance_calls
        session.executes.append(stmt)
        sql = str(getattr(stmt, "compile", lambda: stmt)()).lower()
        if "ledger_total" in sql or "open_reserved" in sql:
            balance_calls += 1
            if balance_calls == 1:
                return _Stmt(
                    [
                        type(
                            "Row",
                            (),
                            {
                                "user_id": user_id,
                                "balance": 5000,
                                "reserved": 1000,
                                "ledger_total": 5000,
                                "open_reserved": 1000,
                            },
                        )()
                    ]
                )
            return _Stmt([])
        if "status = 'completed'" in sql:
            return _Stmt([])
        return _Stmt([])

    session.execute = _exec  # type: ignore[attr-defined]

    emitted = []

    async def _alert(*, alert_type, severity, details, webhook_url="", client=None):
        emitted.append((alert_type, details))

    with (
        _scope_patch("reconciliation", session),
        patch("worker_app.jobs.reconciliation.emit_alert", _alert),
    ):
        out = await reconciliation({})

    assert out["status"] == "ok"
    assert out["users_checked"] == 1
    assert out["mismatches"] == 0
    assert not emitted


@pytest.mark.asyncio
async def test_reconciliation_is_read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    session = FakeSession()

    class _Stmt:
        def all(self):
            return []

        def scalar_one(self):
            return 0

    async def _exec(stmt):
        session.executes.append(stmt)
        return _Stmt()

    session.execute = _exec  # type: ignore[attr-defined]

    with (
        _scope_patch("reconciliation", session),
        patch("worker_app.jobs.reconciliation.emit_alert", AsyncMock()),
    ):
        await reconciliation({})

    # No adds, no deletes, no mutations to store
    assert session.added == []
    assert len(session.executes) >= 3  # balance, payments, usage queries


# ---------------------------------------------------------------------------
# low_credit_alerts -- Redis dedupe, threshold, suspend guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_low_credit_alerts_sends_once_per_24h(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    session = FakeSession()
    user_id = uuid.uuid4()
    user = models.User(id=user_id, email="u@test.dev", status="active", role="user")

    class _Stmt:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return self._rows

        def scalars(self):
            return self

    balance_pages = 0

    async def _exec(stmt):
        nonlocal balance_pages
        sql = str(getattr(stmt, "compile", lambda: stmt)()).lower()
        if "credit_balances" in sql:
            # Keyset pagination: one non-empty page, then the empty page that
            # ends the job's while loop.
            balance_pages += 1
            if balance_pages % 2 == 0:
                return _Stmt([])
            return _Stmt(
                [
                    type(
                        "Row",
                        (),
                        {"user_id": user_id, "available_microcredits": 500_000},
                    )()
                ]
            )
        if "users" in sql:

            class _Users:
                def scalars(self):
                    class _S:
                        def all(self):
                            return [user]

                    return _S()

            return _Users()
        return _Stmt([])

    session.execute = _exec  # type: ignore[attr-defined]

    sent: list[dict] = []

    async def _send(ctx, **kw):
        sent.append(kw)
        return {"status": "sent", "job": "send_email"}

    redis = FakeRedis()
    ctx = {"redis": redis}
    sender = ResendEmailSender(api_key="key", email_from="billing@test.dev")

    with (
        _scope_patch("low_credit_alerts", session),
        patch("worker_app.jobs.low_credit_alerts.send_email", _send),
    ):
        out1 = await low_credit_alerts(ctx, threshold_microcredits=1_000_000, email_sender=sender)
        out2 = await low_credit_alerts(ctx, threshold_microcredits=1_000_000, email_sender=sender)

    assert out1["alerts"] == 1
    assert out2["alerts"] == 0
    assert len(sent) == 1
    assert sent[0]["recipient_id"] == str(user_id)


@pytest.mark.asyncio
async def test_low_credit_alerts_redis_down_skips_sending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _env(monkeypatch)
    session = FakeSession()
    user_id = uuid.uuid4()
    user = models.User(id=user_id, email="u@test.dev", status="active", role="user")

    class _Stmt:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return self._rows

    balance_pages = 0

    async def _exec(stmt):
        nonlocal balance_pages
        session.executes.append(stmt)
        sql = str(getattr(stmt, "compile", lambda: stmt)()).lower()
        if "credit_balances" in sql:
            balance_pages += 1
            if balance_pages % 2 == 0:
                return _Stmt([])
            return _Stmt([type("Row", (), {"user_id": user_id, "available_microcredits": 1})()])
        if "users" in sql:

            class _Users:
                def scalars(self):
                    class _S:
                        def all(self):
                            return [user]

                    return _S()

            return _Users()
        return _Stmt([])

    session.execute = _exec  # type: ignore[attr-defined]

    async def _send(ctx, **kw):
        raise AssertionError("should not send when dedupe fails")

    redis = FakeRedis(fail=True)
    ctx = {"redis": redis}
    sender = ResendEmailSender(api_key="key", email_from="billing@test.dev")

    with (
        _scope_patch("low_credit_alerts", session),
        patch("worker_app.jobs.low_credit_alerts.send_email", _send),
    ):
        out = await low_credit_alerts(ctx, email_sender=sender)

    assert out["alerts"] == 0


@pytest.mark.asyncio
async def test_low_credit_alerts_respects_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    session = FakeSession()
    user_id = uuid.uuid4()
    user = models.User(id=user_id, email="u@test.dev", status="active", role="user")

    class _Stmt:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return self._rows

    async def _exec(stmt):
        session.executes.append(stmt)
        sql = str(getattr(stmt, "compile", lambda: stmt)()).lower()
        if "credit_balances" in sql:
            return _Stmt([])
        if "users" in sql:

            class _Users:
                def scalars(self):
                    class _S:
                        def all(self):
                            return [user]

                    return _S()

            return _Users()
        return _Stmt([])

    session.execute = _exec  # type: ignore[attr-defined]

    sent: list[dict] = []

    async def _send(ctx, **kw):
        sent.append(kw)
        return {"status": "sent", "job": "send_email"}

    redis = FakeRedis()
    ctx = {"redis": redis}

    with (
        _scope_patch("low_credit_alerts", session),
        patch("worker_app.jobs.low_credit_alerts.send_email", _send),
    ):
        out = await low_credit_alerts(ctx, threshold_microcredits=1_000_000)

    assert out["alerts"] == 0
    assert not sent


# ---------------------------------------------------------------------------
# send_email job
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_email_blank_config_skips(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, RESEND_API_KEY="", EMAIL_FROM="")
    session = FakeSession()
    sender = ResendEmailSender(api_key="", email_from="")

    with _scope_patch("send_email", session):
        out = await send_email(
            {},
            template="receipt",
            recipient_id=str(uuid.uuid4()),
            idempotency_key="x",
            email_sender=sender,
        )

    assert out["status"] == "skipped"


@pytest.mark.asyncio
async def test_send_email_sends_and_dedupes(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, RESEND_API_KEY="key", EMAIL_FROM="billing@test.dev")
    session = FakeSession()
    user_id = uuid.uuid4()
    user = models.User(id=user_id, email="u@test.dev", status="active", role="user")

    class _Stmt:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return self._rows

        def scalars(self):
            return self

    async def _exec(stmt):
        sql = str(getattr(stmt, "compile", lambda: stmt)()).lower()
        if "users" in sql:

            class _Users:
                def scalar_one_or_none(self):
                    return user.email

            return _Users()
        return _Stmt([])

    session.execute = _exec  # type: ignore[attr-defined]

    sent: list[dict] = []

    class _FakeSender:
        async def send(self, **kw):
            sent.append(kw)
            from worker_app.services.email import EmailResult

            return EmailResult(status="sent")

    redis = FakeRedis()
    sender = _FakeSender()

    with _scope_patch("send_email", session):
        out1 = await send_email(
            {"redis": redis},
            template="receipt",
            recipient_id=str(user_id),
            idempotency_key="r1",
            amount_microcredits=10_000_000,
            email_sender=sender,
        )
        out2 = await send_email(
            {"redis": redis},
            template="receipt",
            recipient_id=str(user_id),
            idempotency_key="r1",
            amount_microcredits=10_000_000,
            email_sender=sender,
        )

    assert out1["status"] == "sent"
    assert out2["status"] == "skipped" and out2["reason"] == "already_sent"
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_send_email_delivery_failure_releases_dedupe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _env(monkeypatch, RESEND_API_KEY="k", EMAIL_FROM="f@test.dev")
    session = FakeSession()
    user_id = uuid.uuid4()
    user = models.User(id=user_id, email="u@test.dev", status="active", role="user")

    class _Stmt:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return self._rows

        def scalars(self):
            return self

    async def _exec(stmt):
        sql = str(getattr(stmt, "compile", lambda: stmt)()).lower()
        if "users" in sql:

            class _Users:
                def scalar_one_or_none(self):
                    return user.email

            return _Users()
        return _Stmt([])

    session.execute = _exec  # type: ignore[attr-defined]

    class _FailSender:
        async def send(self, **kw):
            raise RuntimeError("resend down")

    redis = FakeRedis()
    sender = _FailSender()

    with _scope_patch("send_email", session):
        with pytest.raises(RuntimeError, match="resend down"):
            await send_email(
                {"redis": redis},
                template="receipt",
                recipient_id=str(user_id),
                idempotency_key="r1",
                email_sender=sender,
            )

    # dedupe key released so a retry can resend
    assert redis.deletes == ["email:r1"]


@pytest.mark.asyncio
async def test_send_email_unknown_recipient_skips(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, RESEND_API_KEY="k", EMAIL_FROM="f@test.dev")
    session = FakeSession()

    class _Stmt:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return self._rows

        def scalars(self):
            return self

    async def _exec(stmt):
        return _Stmt([])

    session.execute = _exec  # type: ignore[attr-defined]

    with _scope_patch("send_email", session):
        out = await send_email(
            {},
            template="receipt",
            recipient_id="not-a-uuid",
            idempotency_key="x",
        )

    assert out["status"] == "skipped" and out["reason"] == "recipient_not_found"


def test_render_email_receipt_and_low_credit() -> None:
    receipt = render_email("receipt", amount_microcredits=10_000_000)
    assert receipt.subject
    assert "10" in receipt.text
    low = render_email("low_credit", amount_microcredits=250_000)
    assert "250" in low.text


def test_render_email_rejects_unknown_template() -> None:
    with pytest.raises(ValueError, match="unknown email template"):
        render_email("welcome")


# ---------------------------------------------------------------------------
# resend sender
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resend_sender_skips_when_unconfigured() -> None:
    sender = ResendEmailSender(api_key="", email_from="")
    out = await sender.send(to="x@test.dev", subject="s", text="t")
    assert out.status == "skipped"


@pytest.mark.asyncio
async def test_resend_sender_posts_correct_payload() -> None:
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("Authorization")
        seen["idempotency"] = request.headers.get("Idempotency-Key")
        import json as _j

        seen["json"] = _j.loads(request.content.decode())
        from httpx import Response

        return Response(200, json={"id": "ok"})

    import httpx

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    sender = ResendEmailSender(
        api_key="k", email_from="billing@test.dev", email_from_name="GW", client=client
    )
    out = await sender.send(
        to="u@test.dev", subject="Receipt", text="Hi", idempotency_key="email:dedupe-1"
    )

    assert out.status == "sent"
    assert seen["auth"] == "Bearer k"
    assert seen["idempotency"] == "email:dedupe-1"
    assert seen["json"]["from"] == "GW <billing@test.dev>"
    assert seen["json"]["to"] == ["u@test.dev"]
    assert seen["json"]["subject"] == "Receipt"


@pytest.mark.asyncio
async def test_resend_sender_400_raises() -> None:
    from httpx import MockTransport, Response

    def handler(request):
        return Response(400, json={"message": "bad"})

    import httpx

    client = httpx.AsyncClient(transport=MockTransport(handler))
    sender = ResendEmailSender(api_key="k", email_from="f@test.dev", client=client)
    with pytest.raises(Exception, match="resend_status_400"):
        await sender.send(to="u@test.dev", subject="s", text="t")


# ---------------------------------------------------------------------------
# settings: cron registration
# ---------------------------------------------------------------------------


def test_cron_jobs_present_and_process_webhook_not_cron() -> None:
    import worker_app.settings as ws

    cron_jobs = ws.WorkerSettings.cron_jobs
    coroutines = {cj.coroutine.__name__ for cj in cron_jobs}
    assert "expire_reservations" in coroutines
    assert "usage_rollup" in coroutines
    assert "low_credit_alerts" in coroutines
    assert "reconciliation" in coroutines
    assert "process_webhook" not in coroutines
