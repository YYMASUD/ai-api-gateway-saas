"""Job stub/registration contracts. Real behavior is covered by the dedicated
Phase 5/6 job tests and the Postgres integration suite.
"""

import pytest

from worker_app.jobs import (
    settle_credits,
)


@pytest.mark.asyncio
async def test_settle_credits_is_noop() -> None:
    result = await settle_credits({}, usage_event_id="usage-1")
    assert result == {"status": "noop", "job": "settle_credits"}


def test_phase6_jobs_are_registered() -> None:
    import worker_app.settings as ws

    names = {fn.__name__ for fn in ws.WorkerSettings.functions}
    assert names == {
        "settle_credits",
        "process_webhook",
        "usage_rollup",
        "reconciliation",
        "expire_reservations",
        "send_email",
        "low_credit_alerts",
    }


def test_cron_jobs_present_and_process_webhook_not_cron() -> None:
    import worker_app.settings as ws

    cron_jobs = ws.WorkerSettings.cron_jobs
    coroutines = {cj.coroutine.__name__ for cj in cron_jobs}
    assert "expire_reservations" in coroutines
    assert "usage_rollup" in coroutines
    assert "low_credit_alerts" in coroutines
    assert "reconciliation" in coroutines
    assert "process_webhook" not in coroutines
