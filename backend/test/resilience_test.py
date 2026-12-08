"""Regressions for load, outage and tenant-boundary behaviour.

Each test targets one failure found by driving the running service with concurrent
multi-tenant traffic, a stalled or stopped database, and a real model behind a usage limit.
Only disposable users, organizations and tiers are created, and each is removed by id.
"""

import asyncio
import json
import secrets
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pymongo.errors import AutoReconnect, ServerSelectionTimeoutError

from conftest import delete_org, delete_users
from instacrud import passwords
from instacrud.ai.ai_service import AiServiceClient
from instacrud.ai.usage_tracker import UsageLimitExceeded, UsageTracker
from instacrud.api import middleware
from instacrud.config import settings
from instacrud.database import DatabaseUnavailableError
from instacrud.model.system_model import (
    AiModel, AiServiceProvider, Organization, Role, Tier, Usage, UsageHistory, User,
)
from instacrud.passwords import hash_password, pwd_context, verify_password


@pytest.fixture
async def tenant(http_client):
    """A disposable organization with a system admin and one regular user."""
    suffix = secrets.token_hex(8)
    password = secrets.token_urlsafe(24)
    admin = User(email=f"resilience-admin-{suffix}@example.com", role=Role.ADMIN,
                 hashed_password=pwd_context.hash(password))
    await admin.insert()
    org_id = None
    try:
        login = await http_client.post("/api/v1/signin", json={"email": admin.email, "password": password})
        assert login.status_code == 200, login.text
        admin_h = {"Authorization": f"Bearer {login.json()['access_token']}"}
        response = await http_client.post("/api/v1/admin/organizations", headers=admin_h,
                                         json={"name": f"resilience {suffix}", "code": f"resilience-{suffix}"})
        assert response.status_code == 200, response.text
        org_id = (await Organization.find_one({"code": f"resilience-{suffix}"})).id

        email = f"resilience-user-{suffix}@example.com"
        response = await http_client.post("/api/v1/admin/add_user", headers=admin_h, json={
            "email": email, "password": password, "name": "Resilience fixture",
            "role": "USER", "organization_id": str(org_id),
        })
        assert response.status_code == 200, response.text
        login = await http_client.post("/api/v1/signin", json={"email": email, "password": password})
        assert login.status_code == 200, login.text
        user_h = {"Authorization": f"Bearer {login.json()['access_token']}"}

        yield SimpleNamespace(api=http_client, admin_h=admin_h, user_h=user_h, org_id=org_id,
                              password=password, suffix=suffix)
    finally:
        if org_id:
            for user in await User.find({"organization_id": org_id}).to_list():
                await delete_users(user.id)
            await delete_org(str(org_id))
        await delete_users(admin.id)


# ---------------------------------------------------------------------------
# List filters
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("unsafe_filter", [
    {"$where": "sleep(1000) || true"},
    {"title": {"$regex": "^(a+)+$"}},
    {"$expr": {"$function": {"body": "function(){ return true; }", "args": [], "lang": "js"}}},
])
async def test_conversation_list_rejects_unsafe_filter_operators(tenant, unsafe_filter):
    """Conversation filters go through the same operator allowlist as every other list."""
    response = await tenant.api.get("/api/v1/conversations", headers=tenant.user_h,
                                    params={"filters": json.dumps(unsafe_filter)})
    assert response.status_code == 400, f"Unsafe filter reached the database: {response.text[:200]}"


async def test_conversation_list_filter_rejects_non_object(tenant):
    response = await tenant.api.get("/api/v1/conversations", headers=tenant.user_h,
                                    params={"filters": json.dumps(["not", "an", "object"])})
    assert response.status_code == 400, response.text


async def test_conversation_list_still_filters_by_external_uuid(tenant):
    """The lookup the client relies on (by external_uuid) keeps working."""
    wanted, other = str(uuid4()), str(uuid4())
    for external_uuid in (wanted, other):
        response = await tenant.api.post("/api/v1/conversations", headers=tenant.user_h,
                                         json={"external_uuid": external_uuid, "title": external_uuid})
        assert response.status_code == 200, response.text
    response = await tenant.api.get("/api/v1/conversations", headers=tenant.user_h,
                                    params={"filters": json.dumps({"external_uuid": wanted})})
    assert response.status_code == 200, response.text
    assert [c["title"] for c in response.json()] == [wanted]


# ---------------------------------------------------------------------------
# Fixed route under a CRUD prefix
# ---------------------------------------------------------------------------

async def test_projects_period_is_reachable_and_bounded(tenant):
    """/projects/period must not be captured by /projects/{item_id}, and must be paged."""
    api, headers = tenant.api, tenant.user_h
    response = await api.post("/api/v1/projects", headers=headers, json={
        "code": f"period-{tenant.suffix}", "client_id": None, "name": "Period project",
        "start_date": "2026-03-01T00:00:00Z",
    })
    assert response.status_code == 200, response.text
    window = {"start": "2026-01-01T00:00:00Z", "end": "2026-12-31T00:00:00Z"}

    response = await api.get("/api/v1/projects/period", headers=headers, params=window)
    assert response.status_code == 200, response.text
    assert [p["code"] for p in response.json()] == [f"period-{tenant.suffix}"]

    for bad in ({"limit": 0}, {"limit": 501}, {"limit": -1}, {"skip": -1}):
        response = await api.get("/api/v1/projects/period", headers=headers, params={**window, **bad})
        assert response.status_code == 422, f"{bad} was accepted: {response.text[:200]}"


# ---------------------------------------------------------------------------
# Signup race
# ---------------------------------------------------------------------------

async def test_concurrent_signups_with_one_email_leave_no_ownerless_organization(http_client, test_mode, monkeypatch):
    """Losing signups for an email must not leave organizations nobody owns."""
    if test_mode == "mock":
        monkeypatch.setattr(settings, "OPEN_REGISTRATION", True)
    elif not settings.OPEN_REGISTRATION:
        pytest.skip("open registration is disabled on the live server")

    suffix = secrets.token_hex(8)
    email = f"resilience-signup-{suffix}@example.com"
    names = [f"resilience signup {suffix} {i}" for i in range(8)]
    password = secrets.token_urlsafe(24)
    try:
        responses = await asyncio.gather(*[
            http_client.post("/api/v1/signup", params={"organization_name": name, "load_mock_data": "false"},
                             json={"email": email, "password": password, "name": "Signup race"})
            for name in names
        ])
        assert [r.status_code for r in responses].count(200) == 1, [r.status_code for r in responses]

        user = await User.find_one({"email": email})
        organizations = await Organization.find({"name": {"$in": names}}).to_list()
        assert [org.id for org in organizations] == [user.organization_id], (
            f"{len(organizations)} organizations exist for one account")
    finally:
        user = await User.find_one({"email": email})
        if user:
            await delete_users(user.id)
        organizations = await Organization.find({"name": {"$in": names}}).to_list()
        # On a live server the winning signup provisions its database in a background task;
        # dropping the database while that runs lets the task recreate it afterwards.
        for _ in range(60):
            pending = await Organization.find(
                {"_id": {"$in": [org.id for org in organizations]}, "status": "PROVISIONING"}
            ).count()
            if not pending:
                break
            await asyncio.sleep(0.5)
        for org in organizations:
            await delete_org(str(org.id))


# ---------------------------------------------------------------------------
# Oversized documents
# ---------------------------------------------------------------------------

async def test_document_over_the_storage_limit_is_413(tenant):
    """A stored document over MongoDB's 16 MB limit is the caller's error, not a 500."""
    megabyte = "x" * (1024 * 1024)
    response = await tenant.api.post("/api/v1/conversations", headers=tenant.user_h, json={
        "title": "oversized", "messages": [{"role": "user", "content": megabyte} for _ in range(17)],
    })
    assert response.status_code == 413, response.text[:200]


# ---------------------------------------------------------------------------
# Database outage
# ---------------------------------------------------------------------------

async def test_database_outage_during_auth_is_503_not_401(tenant, test_mode, monkeypatch):
    """A valid token must not be called invalid because the database could not answer.

    Clients end the session on any 401, so an outage reported as 401 signs everyone out.
    """
    if test_mode != "mock":
        pytest.skip("the outage is injected in-process")

    monkeypatch.setattr(User, "get", AsyncMock(side_effect=ServerSelectionTimeoutError("database is down")))
    response = await tenant.api.get("/api/v1/heartbeat", headers=tenant.user_h)
    assert response.status_code == 503, response.text
    assert response.headers.get("retry-after")
    assert "database is down" not in response.text
    monkeypatch.undo()

    async def unreachable(_organization_id):
        raise DatabaseUnavailableError("Cannot connect to database")
    monkeypatch.setattr(middleware, "switch_to_org_db", unreachable)
    response = await tenant.api.get("/api/v1/clients", headers=tenant.user_h)
    assert response.status_code == 503, response.text
    monkeypatch.undo()

    # The same token works again as soon as the database does.
    response = await tenant.api.get("/api/v1/heartbeat", headers=tenant.user_h)
    assert response.status_code == 200, response.text


async def test_database_outage_inside_a_request_is_503(tenant, test_mode, monkeypatch):
    if test_mode != "mock":
        pytest.skip("the outage is injected in-process")

    def unreachable(*_args, **_kwargs):
        raise AutoReconnect("connection closed")
    monkeypatch.setattr(Organization, "find_all", unreachable)
    response = await tenant.api.get("/api/v1/admin/organizations", headers=tenant.admin_h)
    assert response.status_code == 503, response.text
    assert response.headers.get("retry-after")


# ---------------------------------------------------------------------------
# Password hashing
# ---------------------------------------------------------------------------

async def test_password_hashing_runs_off_the_event_loop(monkeypatch):
    """bcrypt on the event loop stalls every request the worker is serving."""
    loop_thread = threading.current_thread()
    seen = []

    class RecordingContext:
        def hash(self, password):
            seen.append(threading.current_thread())
            return pwd_context.hash(password)

        def verify(self, password, hashed):
            seen.append(threading.current_thread())
            return pwd_context.verify(password, hashed)

    monkeypatch.setattr(passwords, "pwd_context", RecordingContext())
    hashed = await hash_password("correct horse")
    assert await verify_password("correct horse", hashed) is True
    assert await verify_password("wrong horse", hashed) is False
    assert len(seen) == 3 and all(thread is not loop_thread for thread in seen)


async def test_sign_in_does_not_hash_on_the_event_loop(tenant, test_mode, monkeypatch):
    if test_mode != "mock":
        pytest.skip("observes the server's threads in-process")

    loop_thread = threading.current_thread()
    seen = []
    real_verify = pwd_context.verify

    def recording_verify(password, hashed):
        seen.append(threading.current_thread())
        return real_verify(password, hashed)

    monkeypatch.setattr(pwd_context, "verify", recording_verify)
    response = await tenant.api.post("/api/v1/signin", json={
        "email": f"resilience-user-{tenant.suffix}@example.com", "password": tenant.password})
    assert response.status_code == 200, response.text
    assert seen and all(thread is not loop_thread for thread in seen)


# ---------------------------------------------------------------------------
# AI usage limit
# ---------------------------------------------------------------------------

@pytest.fixture
async def metered_org(initialized_system_db):
    """An organization on a tier with a 1.0 credit allowance, and one of its users."""
    suffix = secrets.token_hex(8)
    tier = Tier(tier=10**6 + secrets.randbelow(10**6), name=f"resilience {suffix}",
                code=f"resilience-{suffix}", usage=1.0)
    await tier.insert()
    org = Organization(name=f"resilience usage {suffix}", code=f"resilience-usage-{suffix}", tier_id=tier.id)
    await org.insert()
    user = User(email=f"resilience-usage-{suffix}@example.com", organization_id=org.id)
    await user.insert()
    try:
        yield SimpleNamespace(tier=tier, org=org, user=user)
    finally:
        await Usage.find({"organization_id": org.id}).delete_many()
        await UsageHistory.find({"organization_id": org.id}).delete_many()
        await user.delete()
        await org.delete()
        await tier.delete()


async def test_usage_is_recorded_past_the_limit_and_then_refused_up_front(metered_org):
    """The cost of a finished call is always recorded; the next call is refused before it is made."""
    user_id, org_id = metered_org.user.id, metered_org.org.id

    await UsageTracker.ensure_quota_available(user_id)          # nothing used yet
    await UsageTracker.check_and_increment_usage(user_id, 0.6)
    await UsageTracker.ensure_quota_available(user_id)          # 0.6 of 1.0
    await UsageTracker.check_and_increment_usage(user_id, 0.6)  # the provider was already paid

    usage = await Usage.find_one({"organization_id": org_id})
    assert usage.usage == pytest.approx(1.2), "A charge for a completed call was dropped"
    with pytest.raises(UsageLimitExceeded):
        await UsageTracker.ensure_quota_available(user_id)


async def test_ai_client_refuses_a_call_when_the_allowance_is_used_up(metered_org):
    """Every provider call starts with this check, streaming included."""
    user_id = metered_org.user.id
    model = AiModel(service=AiServiceProvider.OLLAMA, name="resilience", model_identifier="resilience-model")
    await UsageTracker.check_and_increment_usage(user_id, 1.0)

    with pytest.raises(UsageLimitExceeded):
        await AiServiceClient(ai_model=model, user_id=user_id)._check_tier_access()
    with pytest.raises(UsageLimitExceeded):
        async for _ in AiServiceClient(ai_model=model, user_id=user_id).get_completion_streaming("hello"):
            pytest.fail("A model call was started for an organization over its limit")

    # Unmetered internal calls are not subject to an organization's allowance.
    await AiServiceClient(ai_model=model, user_id=user_id, track_usage=False)._check_tier_access()


async def test_expired_usage_window_is_rolled_over_once_under_concurrency(metered_org):
    """Requests that all find the same expired window must record its history once."""
    user_id, org_id = metered_org.user.id, metered_org.org.id
    now = datetime.now(tz=timezone.utc)
    await Usage(organization_id=org_id, usage=0.5, created_at=now - timedelta(days=2),
                reset_at=now - timedelta(days=1)).insert()

    await asyncio.gather(*[UsageTracker.check_and_increment_usage(user_id, 0.01) for _ in range(10)])

    history = await UsageHistory.find({"organization_id": org_id}).to_list()
    assert [h.usage for h in history] == [0.5], f"{len(history)} history rows for one period"
    current = await Usage.find({"organization_id": org_id}).to_list()
    assert len(current) == 1 and current[0].usage == pytest.approx(0.10)
