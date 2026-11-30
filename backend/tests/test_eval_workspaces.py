"""`TRET_EVAL_WORKSPACES`: every evaluation HTTP surface is a 404 for a workspace outside the list,
the same 404 a feature that is off gives; an empty list means every workspace."""
# ruff: noqa: F811 - the imported fixture is used by name as a test argument
from __future__ import annotations

import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.test_batches_core import world  # noqa: F401 - fixture
from tret.api import (
    eval_credibility,
    eval_divergence,
    eval_jury,
    eval_tournaments,
    peer_taxonomy,
    report_extractions,
)
from tret.api.auth import current_user
from tret.api.workspace import WorkspaceContext, current_workspace
from tret.config import eval_workspace_allowed, get_settings
from tret.db.engine import get_db
from tret.db.models import Workspace

# (label, method, path): one request per surface, each of which answers something other than the
# guard's plain "Not found" for an allowed workspace (a list, or a named row that does not exist).
SURFACES = [
    ("tournaments", "get", "/api/eval/tournaments"),
    ("tournaments:id", "get", f"/api/eval/tournaments/{uuid.uuid4()}"),
    ("anchor-sets", "get", "/api/eval/anchor-sets"),
    ("jury", "get", f"/api/eval/jury/freezes/{uuid.uuid4()}"),
    ("credibility", "get", "/api/eval/credibility"),
    ("divergence", "get", "/api/eval/divergence"),
    ("extractions:review", "get", "/api/report-extractions/review"),
    ("extractions:report", "get", f"/api/disclosure-reports/{uuid.uuid4()}/extractions"),
    ("extractions:id", "get", f"/api/report-extractions/{uuid.uuid4()}"),
    ("taxonomy", "get", "/api/company-classifications"),
]


@pytest.fixture
def env(world, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "eval_tournament", "on")
    monkeypatch.setattr(s, "eval_jury", "on")
    monkeypatch.setattr(s, "eval_credibility", True)
    monkeypatch.setattr(s, "eval_divergence", True)
    monkeypatch.setattr(s, "disclosure_extract", "on")
    monkeypatch.setattr(s, "peer_taxonomy", "on")
    app = FastAPI()
    for mod in (eval_tournaments, eval_jury, eval_credibility, eval_divergence, report_extractions, peer_taxonomy):
        app.include_router(mod.router)
    app.include_router(eval_tournaments.anchors_router)
    state = {"ws": world.ws.id}

    async def _db():
        async with world.factory() as db:
            yield db

    async def _user():
        return world.user

    async def _ws():
        return WorkspaceContext(Workspace(id=state["ws"], name="W", kind="team"), "admin")

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[current_user] = _user
    app.dependency_overrides[current_workspace] = _ws
    with TestClient(app) as c:
        yield c, world.ws.id, s


def is_guard_404(r) -> bool:
    return r.status_code == 404 and r.json().get("detail") == "Not found"


def test_helper_semantics(monkeypatch):
    s = get_settings()
    w1, w2 = uuid.uuid4(), uuid.uuid4()
    monkeypatch.setattr(s, "eval_workspaces", "")
    assert eval_workspace_allowed(w1) and eval_workspace_allowed(w2)
    monkeypatch.setattr(s, "eval_workspaces", f" {w1} , {str(w2).upper()},,")
    assert eval_workspace_allowed(w1) and eval_workspace_allowed(w2)
    assert eval_workspace_allowed(str(w1).replace("-", ""))
    assert not eval_workspace_allowed(uuid.uuid4())
    # a partial id never matches
    monkeypatch.setattr(s, "eval_workspaces", str(w1)[:8])
    assert not eval_workspace_allowed(w1)


@pytest.mark.parametrize("label,method,path", SURFACES, ids=[x[0] for x in SURFACES])
def test_workspace_outside_the_list_is_a_404(env, monkeypatch, label, method, path):
    c, ws_id, s = env
    monkeypatch.setattr(s, "eval_workspaces", str(uuid.uuid4()))
    assert is_guard_404(getattr(c, method)(path))


@pytest.mark.parametrize("label,method,path", SURFACES, ids=[x[0] for x in SURFACES])
def test_workspace_in_the_list_is_not(env, monkeypatch, label, method, path):
    c, ws_id, s = env
    monkeypatch.setattr(s, "eval_workspaces", f"{uuid.uuid4()},{ws_id}")
    assert not is_guard_404(getattr(c, method)(path))


@pytest.mark.parametrize("label,method,path", SURFACES, ids=[x[0] for x in SURFACES])
def test_an_empty_list_allows_every_workspace(env, monkeypatch, label, method, path):
    c, ws_id, s = env
    monkeypatch.setattr(s, "eval_workspaces", "")
    assert not is_guard_404(getattr(c, method)(path))


def test_write_routes_are_gated_too(env, monkeypatch):
    c, ws_id, s = env
    monkeypatch.setattr(s, "eval_workspaces", str(uuid.uuid4()))
    assert is_guard_404(c.post("/api/eval/jury/preview", json={}))
    assert is_guard_404(c.post("/api/eval/tournaments", json={}))
    assert is_guard_404(c.put(f"/api/report-extractions/{uuid.uuid4()}/review", json={}))
    assert is_guard_404(c.put("/api/company-classifications/manual", json={}))


def test_a_feature_that_is_off_still_answers_first(env, monkeypatch):
    c, ws_id, s = env
    monkeypatch.setattr(s, "eval_workspaces", str(uuid.uuid4()))
    monkeypatch.setattr(s, "eval_divergence", False)
    assert is_guard_404(c.get("/api/eval/divergence"))
