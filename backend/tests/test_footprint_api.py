"""GET /api/footprint: workspace scoping, as-recorded figures, per-reply checks."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest
import pytest_asyncio
from argon2 import PasswordHasher
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from tests.evals.golden_world import install_sqlite_type_shims
from tret.api import auth
from tret.api import footprint as footprint_api
from tret.db.engine import get_db
from tret.db.models import (
    AnalysisRun,
    Base,
    Conversation,
    Harness,
    Project,
    Run,
    User,
    Workspace,
    WorkspaceMember,
)

PASSWORD = "correct-horse-battery-1"
HASHER = PasswordHasher()


@pytest_asyncio.fixture
async def session_factory():
    install_sqlite_type_shims()
    eng = create_async_engine(
        "sqlite+aiosqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(eng, expire_on_commit=False)
    await eng.dispose()


@pytest_asyncio.fixture
async def client(session_factory):
    app = FastAPI()
    app.include_router(auth.router)
    app.include_router(footprint_api.router)

    async def _get_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = _get_db
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def _workspace(session_factory, name: str, email: str):
    ws = Workspace(id=uuid.uuid4(), name=name, kind="team")
    project = Project(id=uuid.uuid4(), workspace_id=ws.id, name="P")
    user = User(
        id=uuid.uuid4(),
        email=email,
        display_name=name,
        password_hash=HASHER.hash(PASSWORD),
        role="analyst",
    )
    harness = Harness(
        workspace_id=ws.id, name="Chat", task_profile="chat", model_policy={"mode": "auto"}, tool_names=[]
    )
    async with session_factory() as db:
        db.add_all([ws, project, user, WorkspaceMember(user_id=user.id, workspace_id=ws.id, role="analyst"), harness])
        await db.commit()
    return project, user, harness


def _accounting(**over) -> dict:
    base = {
        "co2e_g": 2.0,
        "energy_wh": 4.0,
        "energy_wh_total": 5.0,
        "uncertainty": {"co2e_g_low": 1.0, "co2e_g_high": 3.0},
        "baseline": {"avoided_usd": 0.03},
        "cost": {"baseline_usd": 0.04, "avoided_usd": 0.03},
        "water": {"water_ml": 7.0},
    }
    base.update(over)
    return base


async def _login(client, email):
    r = await client.post("/api/auth/login", json={"email": email, "password": PASSWORD})
    assert r.status_code == 200, r.text


async def _seed_run(session_factory, project, harness, conv_id, *, age_days=0, **over):
    run = Run(
        id=uuid.uuid4(),
        project_id=project.id,
        harness_id=harness.id,
        conversation_id=conv_id,
        task_type="chat",
        task_input={},
        document_ids=[],
        status="completed",
        messages=[],
        model_used="anthropic/test",
        cost_usd=Decimal("0.01"),
        energy_wh=Decimal("5"),
        energy_accounting=_accounting(),
        created_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=age_days),
    )
    for k, v in over.items():
        setattr(run, k, v)
    async with session_factory() as db:
        db.add(run)
        await db.commit()
    return run


def _msg(run_id, grounding=None, ts=None, **extra):
    return {
        "role": "assistant",
        "content": "x",
        "run_id": str(run_id),
        "ts": (ts or datetime.now(timezone.utc)).isoformat(),
        "model_used": "anthropic/test",
        "grounding": grounding,
        **extra,
    }


async def test_runs_are_workspace_scoped_and_read_as_recorded(client, session_factory):
    project, user, harness = await _workspace(session_factory, "A", "a@example.com")
    other_project, _, other_harness = await _workspace(session_factory, "B", "b@example.com")
    run = await _seed_run(session_factory, project, harness, None)
    legacy = await _seed_run(session_factory, project, harness, None, energy_accounting=None, energy_wh=None)
    await _seed_run(session_factory, other_project, other_harness, None)

    await _login(client, user.email)
    body = (await client.get("/api/footprint")).json()
    assert {r["id"] for r in body["runs"]} == {str(run.id), str(legacy.id)}
    row = next(r for r in body["runs"] if r["id"] == str(run.id))
    assert row["cost_usd"] == pytest.approx(0.01)
    assert row["energy_wh"] == 5.0 and row["energy_wh_compute"] == 4.0
    assert (row["co2e_g"], row["co2e_g_low"], row["co2e_g_high"]) == (2.0, 1.0, 3.0)
    assert row["water_ml"] == 7.0
    assert row["avoided_usd"] == pytest.approx(0.03) and row["baseline_usd"] == pytest.approx(0.04)
    # A run with no estimate reports null, never 0.
    old = next(r for r in body["runs"] if r["id"] == str(legacy.id))
    assert old["co2e_g"] is None and old["energy_wh"] is None and old["water_ml"] is None


async def test_days_window_limits_runs(client, session_factory):
    project, user, harness = await _workspace(session_factory, "A", "a@example.com")
    recent = await _seed_run(session_factory, project, harness, None, age_days=1)
    await _seed_run(session_factory, project, harness, None, age_days=40)
    await _login(client, user.email)
    assert len((await client.get("/api/footprint")).json()["runs"]) == 2
    windowed = (await client.get("/api/footprint?days=7")).json()["runs"]
    assert [r["id"] for r in windowed] == [str(recent.id)]


async def test_checks_are_derived_per_reply_and_scoped(client, session_factory):
    project, user, harness = await _workspace(session_factory, "A", "a@example.com")
    other_project, _, other_harness = await _workspace(session_factory, "B", "b@example.com")
    conv_id = uuid.uuid4()
    clean = await _seed_run(session_factory, project, harness, conv_id)
    fixed = await _seed_run(session_factory, project, harness, conv_id)
    open_ = await _seed_run(session_factory, project, harness, conv_id, stop_reason="max_tokens")
    plain = await _seed_run(session_factory, project, harness, conv_id)
    conv = Conversation(
        id=conv_id,
        project_id=project.id,
        harness_id=harness.id,
        title="S",
        messages=[
            {"role": "user", "content": "q"},
            _msg(clean.id, {"checked": True, "status": "clean", "attempts": 0, "unsupported": []}),
            _msg(fixed.id, {"checked": True, "status": "repaired", "attempts": 1, "unsupported": []}),
            _msg(
                open_.id,
                {"checked": True, "status": "unresolved", "attempts": 2, "unsupported": ["1", "2"]},
            ),
            _msg(plain.id, None),
        ],
    )
    other_conv = Conversation(
        id=uuid.uuid4(),
        project_id=other_project.id,
        harness_id=other_harness.id,
        title="Other",
        messages=[_msg(uuid.uuid4(), {"checked": True, "status": "clean", "attempts": 0, "unsupported": []})],
    )
    async with session_factory() as db:
        db.add_all([conv, other_conv])
        db.add(AnalysisRun(project_id=project.id, run_id=clean.id, code="1", code_sha="x", row_count=1))
        await db.commit()

    await _login(client, user.email)
    checks = (await client.get("/api/footprint")).json()["checks"]
    by_run = {c["run_id"]: c for c in checks}
    assert set(by_run) == {str(clean.id), str(fixed.id), str(open_.id), str(plain.id)}
    assert by_run[str(clean.id)]["number_check"] == "clean"
    assert by_run[str(clean.id)]["own_method_runs"] == 1
    assert by_run[str(fixed.id)]["number_check"] == "repaired"
    assert by_run[str(open_.id)]["number_check"] == "unresolved"
    assert by_run[str(open_.id)]["unsupported_count"] == 2
    assert by_run[str(open_.id)]["cut_off"] is True
    assert by_run[str(plain.id)]["number_check"] is None
    assert by_run[str(plain.id)]["cut_off"] is False
    assert all(c["conversation_id"] == str(conv.id) for c in checks)


async def test_old_replies_fall_outside_the_window(client, session_factory):
    project, user, harness = await _workspace(session_factory, "A", "a@example.com")
    run = await _seed_run(session_factory, project, harness, None)
    old_ts = datetime.now(timezone.utc) - timedelta(days=40)
    conv = Conversation(
        id=uuid.uuid4(), project_id=project.id, harness_id=harness.id, title="S",
        messages=[_msg(run.id, None, ts=old_ts)],
    )
    async with session_factory() as db:
        db.add(conv)
        await db.commit()
    await _login(client, user.email)
    assert len((await client.get("/api/footprint")).json()["checks"]) == 1
    assert (await client.get("/api/footprint?days=7")).json()["checks"] == []


async def test_requires_login(client):
    assert (await client.get("/api/footprint")).status_code in (401, 403)
