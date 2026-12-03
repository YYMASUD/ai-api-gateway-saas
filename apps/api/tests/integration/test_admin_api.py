"""Phase 7 integration tests for the admin console API.

These drive the real FastAPI app over ASGI against PostgreSQL, with the real
Alembic-migrated schema and a live Redis for the spend circuit breaker.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import httpx
import pytest
import pytest_asyncio
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.core.errors import AuthenticationError
from app.core.security import create_access_token
from app.db.models import APIKey, AuditLog, CreditBalance, UsageEvent, User
from app.db.session import get_db
from app.main import create_app
from app.services.api_key_service import APIKeyService, SQLAlchemyAPIKeyRepository

REDIS_URL = "redis://127.0.0.1:6379/15"


def _settings() -> Settings:
    return Settings(
        environment="test",
        database_url="postgresql+asyncpg://unused/unused",
        redis_url=REDIS_URL,
        litellm_master_key="test-placeholder",
        jwt_secret="integration-admin-secret",
        api_key_pepper="test-pepper",
        global_daily_spend_cap_microcredits=1_000,
    )


def _token(settings: Settings, user_id: uuid.UUID) -> dict[str, str]:
    token = create_access_token(
        str(user_id),
        settings.jwt_secret,
        settings.jwt_issuer,
        settings.jwt_audience,
        30,
    )
    return {"Authorization": f"Bearer {token}"}


async def _make_user(
    session: AsyncSession,
    *,
    email: str,
    role: str = "user",
    status: str = "active",
    balance: int = 0,
) -> User:
    user = User(id=uuid.uuid4(), email=email, role=role, status=status)
    session.add(user)
    await session.flush()
    if balance:
        session.add(
            CreditBalance(
                id=uuid.uuid4(),
                user_id=user.id,
                balance=balance,
                reserved=0,
                lifetime_purchased_microcredits=balance,
                lifetime_spent_microcredits=0,
            )
        )
    await session.commit()
    return user


@pytest_asyncio.fixture
async def redis_client() -> AsyncIterator[Redis]:
    client = Redis.from_url(REDIS_URL, decode_responses=True)
    await client.flushdb()
    try:
        yield client
    finally:
        await client.flushdb()
        await client.aclose()


@pytest_asyncio.fixture
async def api(
    session_factory: async_sessionmaker[AsyncSession],
    redis_client: Redis,
) -> AsyncIterator[tuple[httpx.AsyncClient, Settings]]:
    settings = _settings()
    app = create_app(settings)
    app.state.redis = redis_client

    async def _override_db() -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    app.dependency_overrides[get_db] = _override_db
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client, settings
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_admin_endpoints_reject_non_admins(
    api: tuple[httpx.AsyncClient, Settings],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    client, settings = api
    async with session_factory() as session:
        plain = await _make_user(session, email="plain@example.com")

    anonymous = await client.get("/admin/overview")
    assert anonymous.status_code == 401
    assert anonymous.json()["error"]["code"] == "invalid_token"

    forbidden = await client.get("/admin/overview", headers=_token(settings, plain.id))
    assert forbidden.status_code == 403
    assert forbidden.json()["error"]["code"] == "forbidden"


@pytest.mark.asyncio
async def test_admin_lists_users_with_search_and_pagination(
    api: tuple[httpx.AsyncClient, Settings],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    client, settings = api
    async with session_factory() as session:
        admin = await _make_user(session, email="root@example.com", role="admin")
        await _make_user(session, email="alice@acme.test", balance=5_000)
        await _make_user(session, email="bob@acme.test", balance=2_500)
        await _make_user(session, email="carol@other.test")
        headers = _token(settings, admin.id)

    page = await client.get(
        "/admin/users", params={"query": "acme", "limit": 1, "offset": 0}, headers=headers
    )
    assert page.status_code == 200
    body = page.json()
    assert body["total"] == 2
    assert len(body["items"]) == 1
    assert body["limit"] == 1 and body["offset"] == 0

    second = await client.get(
        "/admin/users", params={"query": "acme", "limit": 1, "offset": 1}, headers=headers
    )
    assert second.status_code == 200
    other_ids = {second.json()["items"][0]["id"]}
    assert other_ids.isdisjoint({item["id"] for item in body["items"]})

    overview = await client.get("/admin/overview", headers=headers)
    assert overview.status_code == 200
    data = overview.json()
    assert data["users_total"] == 4
    assert data["users_active"] == 4
    assert data["total_balance_microcredits"] == 7_500
    assert data["circuit_breaker"]["cap_microcredits"] == 1_000
    assert data["circuit_breaker"]["tripped"] is False


@pytest.mark.asyncio
async def test_admin_user_detail_reports_usage_and_keys(
    api: tuple[httpx.AsyncClient, Settings],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    client, settings = api
    async with session_factory() as session:
        admin = await _make_user(session, email="root@example.com", role="admin")
        target = await _make_user(session, email="dave@acme.test", balance=9_000)
        session.add(
            APIKey(
                id=uuid.uuid4(),
                user_id=target.id,
                name="prod",
                prefix="ABCDEFGH",
                key_hash="a" * 64,
                scopes=["chat"],
            )
        )
        session.add(
            UsageEvent(
                id=uuid.uuid4(),
                user_id=target.id,
                model="gpt-4o-mini",
                prompt_tokens=120,
                completion_tokens=30,
                total_tokens=150,
                cost_microcredits=400,
                status="success",
            )
        )
        await session.commit()
        headers = _token(settings, admin.id)
        target_id = str(target.id)

    detail = await client.get(f"/admin/users/{target_id}", headers=headers)
    assert detail.status_code == 200
    body = detail.json()
    assert body["email"] == "dave@acme.test"
    assert body["balance_microcredits"] == 9_000
    assert body["active_key_count"] == 1
    assert body["usage_last_7_days"] == {
        "requests": 1,
        "prompt_tokens": 120,
        "completion_tokens": 30,
        "cost_microcredits": 400,
    }

    missing = await client.get(f"/admin/users/{uuid.uuid4()}", headers=headers)
    assert missing.status_code == 404


@pytest.mark.asyncio
async def test_admin_suspend_blocks_the_user_and_writes_an_audit_row(
    api: tuple[httpx.AsyncClient, Settings],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    client, settings = api
    async with session_factory() as session:
        admin = await _make_user(session, email="root@example.com", role="admin")
        target = await _make_user(session, email="erin@acme.test", balance=1_000)
        headers = _token(settings, admin.id)
        target_headers = _token(settings, target.id)
        target_id = str(target.id)

    suspended = await client.patch(
        f"/admin/users/{target_id}", json={"status": "suspended"}, headers=headers
    )
    assert suspended.status_code == 200
    assert suspended.json()["status"] == "suspended"

    blocked = await client.get("/auth/me", headers=target_headers)
    assert blocked.status_code == 403
    assert blocked.json()["error"]["code"] == "user_suspended"

    logs = await client.get(
        "/admin/audit-logs", params={"action": "admin.user.suspend"}, headers=headers
    )
    assert logs.status_code == 200
    entries = logs.json()
    assert len(entries) == 1
    assert entries[0]["target_id"] == target_id
    assert entries[0]["metadata"]["previous_status"] == "active"

    reactivated = await client.patch(
        f"/admin/users/{target_id}", json={"status": "active"}, headers=headers
    )
    assert reactivated.status_code == 200
    assert reactivated.json()["status"] == "active"

    async with session_factory() as session:
        rows = (await session.execute(select(AuditLog))).scalars().all()
    assert {row.action for row in rows} == {
        "admin.user.suspend",
        "admin.user.reactivate",
    }


@pytest.mark.asyncio
async def test_admin_suspend_purges_the_cached_api_key_principal(
    api: tuple[httpx.AsyncClient, Settings],
    session_factory: async_sessionmaker[AsyncSession],
    redis_client: Redis,
) -> None:
    client, settings = api
    async with session_factory() as session:
        admin = await _make_user(session, email="root-cache@example.com", role="admin")
        target = await _make_user(session, email="cache-suspend@acme.test", balance=1_000)
        key_service = APIKeyService(SQLAlchemyAPIKeyRepository(session), settings, redis_client)
        _, raw_key = await key_service.create_key(target.id, name="prod", scopes=["models:read"])
        headers = _token(settings, admin.id)
        target_id = str(target.id)
        await session.commit()

    # Warm the 60s principal cache exactly as a real request would.
    async with session_factory() as session:
        warm = APIKeyService(SQLAlchemyAPIKeyRepository(session), settings, redis_client)
        assert (await warm.authenticate(raw_key)).user_id == target_id
        await session.commit()

    suspended = await client.patch(
        f"/admin/users/{target_id}", json={"status": "suspended"}, headers=headers
    )
    assert suspended.status_code == 200

    async with session_factory() as session:
        fresh = APIKeyService(SQLAlchemyAPIKeyRepository(session), settings, redis_client)
        with pytest.raises(AuthenticationError):
            await fresh.authenticate(raw_key)


@pytest.mark.asyncio
async def test_admin_credit_adjustment_is_idempotent_and_rejects_overdraft(
    api: tuple[httpx.AsyncClient, Settings],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    client, settings = api
    async with session_factory() as session:
        admin = await _make_user(session, email="root@example.com", role="admin")
        target = await _make_user(session, email="frank@acme.test", balance=1_000)
        headers = _token(settings, admin.id)
        target_id = str(target.id)

    payload = {
        "amount_microcredits": 2_000,
        "reason": "goodwill after outage",
        "idempotency_key": "adj-1",
    }
    first = await client.post(f"/admin/users/{target_id}/credits", json=payload, headers=headers)
    assert first.status_code == 200
    assert first.json()["balance_microcredits"] == 3_000

    replay = await client.post(f"/admin/users/{target_id}/credits", json=payload, headers=headers)
    assert replay.status_code == 200
    assert replay.json()["balance_microcredits"] == 3_000

    conflict = await client.post(
        f"/admin/users/{target_id}/credits",
        json={**payload, "amount_microcredits": 500},
        headers=headers,
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "idempotency_conflict"

    overdraft = await client.post(
        f"/admin/users/{target_id}/credits",
        json={**payload, "amount_microcredits": -99_999, "idempotency_key": "adj-2"},
        headers=headers,
    )
    assert overdraft.status_code == 409
    assert overdraft.json()["error"]["code"] == "insufficient_credits"

    invalid = await client.post(
        f"/admin/users/{target_id}/credits",
        json={**payload, "amount_microcredits": 0, "idempotency_key": "adj-3"},
        headers=headers,
    )
    assert invalid.status_code == 422


@pytest.mark.asyncio
async def test_admin_spend_cap_and_key_revocation(
    api: tuple[httpx.AsyncClient, Settings],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    client, settings = api
    async with session_factory() as session:
        admin = await _make_user(session, email="root@example.com", role="admin")
        target = await _make_user(session, email="gina@acme.test", balance=4_000)
        key = APIKey(
            id=uuid.uuid4(),
            user_id=target.id,
            name="staging",
            prefix="ZZZZZZZZ",
            key_hash="b" * 64,
            scopes=["chat"],
        )
        session.add(key)
        await session.commit()
        headers = _token(settings, admin.id)
        target_id, key_id = str(target.id), str(key.id)

    cap = await client.put(
        f"/admin/users/{target_id}/spend-cap",
        json={"spend_cap_monthly_microcredits": 12_000},
        headers=headers,
    )
    assert cap.status_code == 200
    assert cap.json()["spend_cap_monthly_microcredits"] == 12_000

    keys = await client.get(f"/admin/users/{target_id}/keys", headers=headers)
    assert keys.status_code == 200
    assert [item["name"] for item in keys.json()] == ["staging"]

    revoked = await client.post(f"/admin/users/{target_id}/keys/{key_id}/revoke", headers=headers)
    assert revoked.status_code == 204

    after = await client.get(f"/admin/users/{target_id}/keys", headers=headers)
    assert after.json()[0]["revoked_at"] is not None

    async with session_factory() as session:
        stored = await session.get(APIKey, uuid.UUID(key_id))
    assert stored is not None and stored.revoked_at is not None


@pytest.mark.asyncio
async def test_admin_circuit_breaker_trips_and_resets(
    api: tuple[httpx.AsyncClient, Settings],
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    client, settings = api
    async with session_factory() as session:
        admin = await _make_user(session, email="root@example.com", role="admin")
        spender = await _make_user(session, email="hank@acme.test", balance=50_000)
        session.add(
            UsageEvent(
                id=uuid.uuid4(),
                user_id=spender.id,
                model="gpt-4o",
                prompt_tokens=1_000,
                completion_tokens=500,
                total_tokens=1_500,
                cost_microcredits=1_500,
                status="success",
                created_at=datetime.now(UTC),
            )
        )
        await session.commit()
        headers = _token(settings, admin.id)

    tripped = await client.get("/admin/circuit-breaker", headers=headers)
    assert tripped.status_code == 200
    state = tripped.json()
    assert state["spent_microcredits"] == 1_500
    assert state["tripped"] is True
    assert state["remaining_microcredits"] == 0

    reset = await client.post("/admin/circuit-breaker/reset", headers=headers)
    assert reset.status_code == 200
    fresh = reset.json()
    assert fresh["tripped"] is False
    assert fresh["baseline_microcredits"] == 1_500

    logs = await client.get(
        "/admin/audit-logs", params={"action": "admin.circuit_breaker.reset"}, headers=headers
    )
    assert logs.status_code == 200
    assert len(logs.json()) == 1
