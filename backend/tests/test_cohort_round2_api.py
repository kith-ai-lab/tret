"""Cohort round 2, API side: continuation turns and default session folders."""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from tests import test_learning_sessions as _sessions
from tests.test_learning_sessions import FOLDER_A, FOLDER_B, _new_session, _set_folders, _setup
from tret.api import chat as chat_api
from tret.db.models import Conversation, Run

pytestmark = pytest.mark.asyncio

# Fixtures shared with test_learning_sessions.py (pytest finds them by module attribute).
session_factory = _sessions.session_factory
client = _sessions.client


async def test_continuation_flag_marks_both_messages_and_strips_tools(client, session_factory):
    await _setup(client, session_factory)
    conv = await _new_session(client)
    sent = await client.post(
        f"/api/chat/{conv['id']}/messages", json={"text": "Continue", "continuation": True}
    )
    assert sent.status_code == 200, sent.text
    async with session_factory() as db:
        run = await db.get(Run, uuid.UUID(sent.json()["run_id"]))
        c = await db.get(Conversation, uuid.UUID(conv["id"]))
    assert c.messages[0]["continuation"] is True
    assert run.task_input["_no_tools"] is True
    assert "cut off at the output limit" in run.task_input["message"]
    assert run.task_input["message"].startswith("Continue")
    # The reply the engine would store carries the flag too.
    assert chat_api._assistant_message(run)["continuation"] is True


async def test_plain_message_is_unchanged(client, session_factory):
    await _setup(client, session_factory)
    conv = await _new_session(client)
    sent = await client.post(f"/api/chat/{conv['id']}/messages", json={"text": "Hello"})
    async with session_factory() as db:
        run = await db.get(Run, uuid.UUID(sent.json()["run_id"]))
        c = await db.get(Conversation, uuid.UUID(conv["id"]))
    assert "continuation" not in c.messages[0]
    assert "_no_tools" not in run.task_input and run.task_input["message"] == "Hello"
    assert "continuation" not in chat_api._assistant_message(run)


async def test_new_session_inherits_the_users_latest_folders(client, session_factory):
    await _setup(client, session_factory)
    old = await _new_session(client)
    await _set_folders(session_factory, old["id"], FOLDER_A, age_s=100)
    new = await _new_session(client)
    assert new["folders"] == FOLDER_A
    # The most recent session with folders wins.
    await _set_folders(session_factory, new["id"], FOLDER_B, age_s=0)
    assert (await _new_session(client))["folders"] == FOLDER_B


async def test_explicit_empty_folders_means_none(client, session_factory):
    await _setup(client, session_factory)
    old = await _new_session(client)
    await _set_folders(session_factory, old["id"], FOLDER_A)
    assert (await _new_session(client, folders=[]))["folders"] == []


async def test_archived_session_folders_are_not_inherited(client, session_factory):
    await _setup(client, session_factory)
    old = await _new_session(client)
    await _set_folders(session_factory, old["id"], FOLDER_A)
    assert (await client.post(f"/api/chat/{old['id']}/archive")).status_code in (200, 204)
    assert (await _new_session(client))["folders"] == []


async def test_other_users_folders_are_never_copied(client, session_factory):
    from tests.test_chat_api import make_member, make_user
    from tret.db.models import Workspace

    await _setup(client, session_factory)
    async with session_factory() as db:
        ws = (await db.execute(select(Workspace))).scalars().first()
        other = make_user("b@example.com")
        db.add_all([other, make_member(other, ws, role="analyst")])
        await db.commit()
    mine = await _new_session(client)
    await _set_folders(session_factory, mine["id"], FOLDER_A)
    # Hand that session to the other user: the logged-in user then has none.
    async with session_factory() as db:
        c = await db.get(Conversation, uuid.UUID(mine["id"]))
        c.created_by = other.id
        await db.commit()
    assert (await _new_session(client))["folders"] == []


# ── review fixes ─────────────────────────────────────────────────────────────
def _veto_gate():
    from tret.engine import extensions as extensions_module
    from tret.engine.extensions import ExtensionAPI, GateResult

    ext = ExtensionAPI(None)

    async def veto(db, workspace_id, action):
        return GateResult(allowed=False, reason="plan_required", detail="no plan")

    ext.add_workspace_gate(veto)
    extensions_module._registry = ext


@pytest.fixture
def _clean_registry():
    from tret.engine import extensions as extensions_module

    extensions_module._registry = None
    yield
    extensions_module._registry = None


async def test_inherited_folders_pass_the_connections_gate(client, session_factory, _clean_registry):
    await _setup(client, session_factory)
    old = await _new_session(client)
    await _set_folders(session_factory, old["id"], FOLDER_A)
    _veto_gate()
    # Omitted field: the session is created, without the inherited folders.
    assert (await _new_session(client))["folders"] == []
    # Explicit list: the gate refuses the request.
    r = await client.post("/api/chat", json={"folders": [{"drive_id": "d", "item_id": "i"}]})
    assert r.status_code == 403


async def test_continuation_ignores_document_ids(client, session_factory):
    await _setup(client, session_factory)
    conv = await _new_session(client)
    sent = await client.post(
        f"/api/chat/{conv['id']}/messages",
        json={"text": "Continue", "continuation": True, "document_ids": [str(uuid.uuid4())]},
    )
    assert sent.status_code == 200, sent.text
    async with session_factory() as db:
        run = await db.get(Run, uuid.UUID(sent.json()["run_id"]))
    assert list(run.document_ids or []) == []


async def test_conversation_summary_names_its_creator(client, session_factory):
    await _setup(client, session_factory)
    conv = await _new_session(client)
    listed = (await client.get("/api/chat")).json()
    assert listed[0]["created_by"] and listed[0]["created_by"] == conv["created_by"]
