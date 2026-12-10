"""Correctness-review fixes in the chat API: rail metadata edits must not bump
`updated_at` (sending a message still does), and saved-file status is one of
uploaded | failed | pending_approval | rejected."""
# ruff: noqa: F811
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from tests.test_learning_sessions import (  # noqa: F401 - fixtures + helpers
    _new_session,
    _setup,
    client,
    session_factory,
)
from tret.api.chat import _saved_file
from tret.db.models import Conversation, Finding

pytestmark = pytest.mark.asyncio


async def _age(session_factory, conv_id: str) -> datetime:
    old = datetime.now(timezone.utc) - timedelta(days=3)
    async with session_factory() as db:
        c = await db.get(Conversation, uuid.UUID(conv_id))
        c.updated_at = old
        await db.commit()
    return await _updated_at(session_factory, conv_id)


async def _updated_at(session_factory, conv_id: str) -> datetime:
    async with session_factory() as db:
        c = await db.get(Conversation, uuid.UUID(conv_id))
        return c.updated_at


async def test_metadata_edits_do_not_bump_updated_at(client, session_factory):
    await _setup(client, session_factory)
    g = (await client.post("/api/chat/groups", json={"title": "G"})).json()
    s = await _new_session(client)
    before = await _age(session_factory, s["id"])

    assert (await client.patch(f"/api/chat/{s['id']}", json={"title": "Renamed"})).status_code == 200
    assert await _updated_at(session_factory, s["id"]) == before
    assert (await client.patch(f"/api/chat/{s['id']}", json={"group_id": g["id"]})).status_code == 200
    assert await _updated_at(session_factory, s["id"]) == before
    await client.post(f"/api/chat/{s['id']}/archive")
    assert await _updated_at(session_factory, s["id"]) == before
    await client.post(f"/api/chat/{s['id']}/unarchive")
    assert await _updated_at(session_factory, s["id"]) == before
    assert (await client.delete(f"/api/chat/groups/{g['id']}")).status_code == 204
    assert await _updated_at(session_factory, s["id"]) == before


async def test_sending_a_message_still_bumps_updated_at(client, session_factory):
    await _setup(client, session_factory)
    s = await _new_session(client)
    before = await _age(session_factory, s["id"])
    sent = await client.post(f"/api/chat/{s['id']}/messages", json={"text": "hi"})
    assert sent.status_code == 200, sent.text
    assert await _updated_at(session_factory, s["id"]) > before


def _finding(status: str, upload):
    return Finding(
        run_id=uuid.uuid4(), project_id=uuid.uuid4(), schema_slug="connected_write",
        subject={}, provenance={}, status=status,
        payload={"filename": "a.csv", "upload": upload},
    )


def test_saved_file_status_values():
    assert _saved_file(_finding("draft", None))["status"] == "pending_approval"
    assert _saved_file(_finding("rejected", None))["status"] == "rejected"
    assert _saved_file(_finding("uploaded", {"status": "uploaded", "path": "x"}))["status"] == "uploaded"
    assert _saved_file(_finding("approved", {"status": "failed", "error": "boom"}))["status"] == "failed"


def _aged_save(seconds: float, *, saved_from="chat_save", upload=None, status="draft"):
    f = _finding(status, upload)
    f.payload = {**f.payload, **({"saved_from": saved_from} if saved_from else {})}
    f.created_at = datetime.now(timezone.utc) - timedelta(seconds=seconds)
    return f


def test_a_chat_save_nobody_decided_is_pending_until_the_window_passes_then_failed():
    from tret.api.chat_files import SAVE_IN_PROGRESS_SECONDS

    assert _saved_file(_aged_save(SAVE_IN_PROGRESS_SECONDS - 10))["status"] == "pending_approval"
    assert _saved_file(_aged_save(SAVE_IN_PROGRESS_SECONDS + 10))["status"] == "failed"
    # an outcome, once there, still decides
    assert _saved_file(_aged_save(10_000, upload={"status": "uploaded", "path": "x"}))["status"] == "uploaded"
    assert _saved_file(_aged_save(10_000, status="rejected"))["status"] == "rejected"


def test_an_agent_proposal_awaiting_approval_stays_pending_however_old():
    old = _aged_save(7 * 24 * 3600, saved_from=None)
    assert _saved_file(old)["status"] == "pending_approval"
    assert _saved_file(old)["chat_save"] is False


def test_the_saved_file_says_whether_it_is_a_chat_save():
    assert _saved_file(_aged_save(5))["chat_save"] is True


def test_a_failed_save_shows_the_tret_subfolder_not_the_folder_root():
    f = _finding("approved", {"status": "failed", "error": "boom"})
    f.payload = {
        **f.payload,
        "filename": "week3/summary.html",
        "target_path": "/Sites/Q3",
        "relative_dir": "week3",
    }
    entry = _saved_file(f)
    # What a connected write really uses: target/tret/<name>, with relative_dir counted once.
    assert entry["path"] == "Sites/Q3/tret/week3/summary.html"
    assert entry["status"] == "failed"


def test_the_stored_upload_path_still_wins_over_the_fallback():
    f = _finding("approved", {"status": "uploaded", "path": "Sites/Q3/tret/a-v1.csv"})
    f.payload = {**f.payload, "target_path": "/Sites/Q3"}
    assert _saved_file(f)["path"] == "Sites/Q3/tret/a-v1.csv"


def test_steps_continuation_keeps_tools_and_differs_from_the_output_limit_one():
    from tret.api.chat import CONTINUATION_INSTRUCTION, STEPS_CONTINUATION_INSTRUCTION, _run_task_input

    steps = _run_task_input("Continue.", [], "", None, None, continue_steps=True)
    assert steps["_continuation_steps"] is True
    assert "_no_tools" not in steps and "_continuation" not in steps
    assert steps["message"].endswith(STEPS_CONTINUATION_INSTRUCTION)
    cut = _run_task_input("Continue.", [], "", None, None, continuation=True)
    assert cut["_no_tools"] is True and cut["message"].endswith(CONTINUATION_INSTRUCTION)
    plain = _run_task_input("Hi", [], "", None, None)
    assert "_continuation_steps" not in plain and plain["message"] == "Hi"


async def test_a_run_that_ran_out_of_steps_is_flagged_on_its_reply(client, session_factory):
    from tret.api.chat import _enrich_messages
    from tret.db.models import Run

    await _setup(client, session_factory)
    s = await _new_session(client)
    async with session_factory() as db:
        conv = await db.get(Conversation, uuid.UUID(s["id"]))
        run = Run(
            project_id=conv.project_id, harness_id=conv.harness_id, task_type="chat",
            conversation_id=conv.id, status="failed", stop_reason="out_of_steps", task_input={},
        )
        db.add(run)
        await db.flush()
        conv.messages = [
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": "partial", "run_id": str(run.id)},
        ]
        await db.commit()
        out = await _enrich_messages(db, conv)
    assert out[1]["out_of_steps"] is True and out[1]["truncated"] is False
    assert out[1]["stop_reason"] == "out_of_steps"


def test_save_key_matches_an_agent_proposal_with_a_later_save_of_the_same_draft():
    # The agent's proposal keeps the drafted file in `source`; a chat save keeps it in
    # `document_id`. Both must key as the same draft so a later save clears the failure.
    proposal = _finding("approved", {"status": "failed", "error": "name taken"})
    proposal.payload = {**proposal.payload, "source": {"kind": "document", "document_id": "d1"}}
    chat_save = _finding("approved", {"status": "uploaded", "path": "Sites/Q3/tret/r-v1.md"})
    chat_save.payload = {**chat_save.payload, "document_id": "d1"}
    assert _saved_file(proposal)["save_key"] == _saved_file(chat_save)["save_key"] == "doc:d1"
    block = _finding("approved", {"status": "uploaded"})
    block.payload = {**block.payload, "message": 3, "fence": 0}
    assert _saved_file(block)["save_key"] == "block:3:0"
    inline = _finding("approved", {"status": "failed"})
    inline.payload = {**inline.payload, "source": {"kind": "inline", "content": "x"}}
    assert _saved_file(inline)["save_key"] is None
