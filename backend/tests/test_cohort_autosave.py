"""Cohort autosave with versions: every deliverable of a finished chat turn is
saved to the session folder as `<stem>-v1`, `-v2`, ... through the same path as
the Save button. Reuses the disposable sqlite/Graph fakes of test_learning_files."""
from __future__ import annotations

import asyncio
import types
import uuid

import pytest
from sqlalchemy import select

from tests import test_learning_files as base
from tret.api import chat, chat_files
from tret.config import get_settings
from tret.db.models import Finding, Run
from tret.services import connections as cs
from tret.services.guardrails import build_catalog, resolve_guardrails, validate_update

env, conn, graph = base.env, base.conn, base.graph

TWO = (
    "# Week 3 summary\n\n"
    "```html\n<html><head><title>Site Deck</title></head><body>x</body></html>\n```\n\n"
    "```csv\nsite,kwh\nA,100\n```\n"
)


def _wctx(env):
    return types.SimpleNamespace(id=env.ws.id)


class _NoEngine:
    async def execute(self, run_id):  # the run is already finished in these tests
        return None


@pytest.fixture(autouse=True)
def _engine(monkeypatch):
    monkeypatch.setattr(chat, "get_harness_engine", lambda: _NoEngine())


async def _turn(env, reply: str, *, continuation: bool = False, stop_reason=None, status="completed"):
    """Finish one chat turn: a stored run with `reply`, recorded and autosaved as
    `_execute_and_record` does after the engine returns."""
    run = Run(
        project_id=env.project.id, harness_id=uuid.uuid4(), task_type="chat",
        conversation_id=env.conv.id, created_by=env.user.id, model_used="m-1",
        status=status, stop_reason=stop_reason,
        task_input={"_continuation": True} if continuation else {},
        messages=[{"role": "assistant", "content": reply}],
    )
    env.db.add(run)
    await env.db.commit()
    await chat._execute_and_record(run.id, env.conv.id)
    while chat._background_tasks:
        await asyncio.gather(*list(chat._background_tasks))
    await env.db.refresh(env.conv)
    return run


def _mains(graph):
    return [c["filename"] for c in graph if not c["filename"].endswith(".audit.json")]


async def _findings(env):
    await env.db.rollback()
    return (await env.db.execute(select(Finding).order_by(Finding.created_at))).scalars().all()


async def test_completed_turn_autosaves_every_block_as_v1(env, conn, graph):
    await _turn(env, TWO)
    assert _mains(graph) == ["site-deck-v1.html", "week-3-summary-v1.csv"]
    fs = await _findings(env)
    assert len(fs) == 2 and all(f.status == "approved" and f.payload["auto"] for f in fs)
    assert all(f.payload["audit"] for f in fs)  # the sidecar was written too
    entries = [chat._saved_file(f) for f in fs]
    assert all(e["auto"] and e["message"] == 0 for e in entries)
    assert sorted(e["fence"] for e in entries) == [0, 1]


async def test_second_turn_with_same_stem_is_v2_and_manual_save_is_next(env, conn, graph):
    await _turn(env, "```md\n# Plan\n- a\n```")
    await _turn(env, "```md\n# Plan\n- b\n```")
    assert _mains(graph) == ["plan-v1.md", "plan-v2.md"]
    # a manual Save of the first block (client name has no version) is the next one
    out = await chat_files.save_file(
        env.conv.id, chat_files.SaveFileBody(filename="plan.md", message=0, fence=0),
        env.user, _wctx(env), env.db,
    )
    assert out["filename"] == "plan-v3.md" and out["requested_filename"] == "plan-v3.md"
    findings = await _findings(env)
    assert [bool(f.payload.get("auto")) for f in findings] == [True, True, False]


async def test_truncated_reply_waits_for_its_continuation(env, conn, graph):
    await _turn(env, "```md\n# Notes\nfirst", stop_reason="max_tokens")  # cut off mid-fence
    assert graph == []
    # a continuation that is cut off again still saves nothing
    env.conv.messages = [*env.conv.messages, {"role": "user", "content": "go on", "continuation": True}]
    await env.db.commit()
    await _turn(env, "\nsecond", continuation=True, stop_reason="max_tokens")
    assert graph == []
    env.conv.messages = [*env.conv.messages, {"role": "user", "content": "go on", "continuation": True}]
    await env.db.commit()
    await _turn(env, "\nthird\n```\n", continuation=True)
    assert _mains(graph) == ["notes-v1.md"]
    assert graph[0]["data"] == b"# Notes\nfirst\nsecond\nthird"
    f = (await _findings(env))[0]
    assert f.payload["message"] == 0  # addressed by the reply's first message, like a manual save


async def test_autosave_off_saves_nothing(env, conn, graph):
    env.ws.settings = {"edition": "cohort", "guardrails": {"autosave": False}}
    await env.db.commit()
    await _turn(env, TWO)
    assert graph == [] and await _findings(env) == []


async def test_standard_edition_never_autosaves(env, conn, graph):
    env.ws.settings = {"edition": "standard", "guardrails": {"autosave": True}}
    await env.db.commit()
    await _turn(env, TWO)
    assert graph == [] and await _findings(env) == []


async def test_no_write_target_saves_nothing_and_does_not_fail(env, conn, graph):
    env.conv.connected_folders = []
    await env.db.commit()
    run_id = (await _turn(env, TWO)).id
    assert graph == [] and await _findings(env) == []
    assert (await env.db.get(Run, run_id)).status == "completed"
    await env.db.refresh(env.conv)
    assert env.conv.messages[-1]["content"] == TWO  # the reply itself was stored


async def test_failing_upload_does_not_fail_the_turn_and_takes_no_version(env, conn, graph, monkeypatch):
    calls = []

    async def boom(db, **kw):
        calls.append(kw["filename"])
        raise cs.ConnectionWriteError("OneDrive is down")

    working = cs.upload_connected_file
    monkeypatch.setattr(cs, "upload_connected_file", boom)
    await _turn(env, "```md\n# Plan\n- a\n```")
    assert env.conv.messages[-1]["content"].startswith("```md")  # the turn was recorded
    assert calls  # the upload was attempted
    # the failed attempt used no version number: the next save is still v1
    monkeypatch.setattr(cs, "upload_connected_file", working)
    await _turn(env, "```md\n# Plan\n- a\n```")
    assert _mains(graph) == ["plan-v1.md"]


async def test_a_block_that_raises_does_not_stop_the_others(env, conn, graph, monkeypatch):
    real = chat_files.write_block
    seen = []

    async def flaky(db, **kw):
        seen.append(kw["filename"])
        if len(seen) == 1:
            raise RuntimeError("boom")
        return await real(db, **kw)

    monkeypatch.setattr(chat_files, "write_block", flaky)
    await _turn(env, TWO)
    assert len(seen) == 2 and _mains(graph) == ["week-3-summary-v1.csv"]


async def test_autosave_ignores_a_run_that_did_not_complete(env, conn, graph):
    await _turn(env, TWO, status="failed")
    assert graph == []


def test_names_follow_the_frontend_slug_rules():
    reply = (
        "# My Plan (v2)!\n\n```md\nno heading here\n```\n\n"
        "```html\n<title> Q3  Review </title><p>x</p>\n```\n\n```md\n# Own Heading\n```\n"
        "```md\nagain\n```\n```python\nprint(1)\n```\n"
    )
    names = [(i, n) for i, n, _ in chat_files.saveable_blocks(reply)]
    assert names == [(0, "my-plan-v2.md"), (1, "q3-review.html"), (2, "own-heading.md"), (3, "my-plan-v2-2.md")]
    assert chat_files.saveable_blocks("plain text") == []


def test_versioned_name_counts_by_stem_and_extension():
    earlier = ["plan-v1.md", "plan-v2.md", "plan.md", "plan-v1.html", "other-v1.md", "Plan-v9.MD"]
    assert chat_files.versioned_name("plan.md", earlier) == "plan-v5.md"
    assert chat_files.versioned_name("plan-v7.md", earlier) == "plan-v5.md"  # no -v7-v5
    assert chat_files.versioned_name("new.csv", earlier) == "new-v1.csv"
    assert chat_files.versioned_name("tret/sub/a.html", ["tret/sub/a-v1.htm"]) == "tret/sub/a-v2.html"
    long = chat_files.versioned_name("x" * 300 + ".md", [])
    assert long.endswith("-v1.md") and len(long) <= 200


# ── the guardrail ────────────────────────────────────────────────────────────
def test_autosave_guardrail_default_validation_and_catalog():
    s = get_settings()
    cohort, standard = {"edition": "cohort"}, {"edition": "standard"}
    assert resolve_guardrails(s, cohort).autosave is True  # on by default in the cohort edition
    assert resolve_guardrails(s, {**cohort, "guardrails": {"autosave": False}}).autosave is False
    assert resolve_guardrails(s, {**standard, "guardrails": {"autosave": True}}).autosave is False
    assert validate_update({"autosave": False}, s) == {"autosave": False}
    from tret.services.guardrails import GuardrailValidationError

    with pytest.raises(GuardrailValidationError):
        validate_update({"autosave": "yes"}, s)
    item = next(i for i in build_catalog(s, cohort)["items"] if i["id"] == "autosave")
    assert item["tier"] == "member" and item["value"] is True and item["adjustable"]
    assert item["title"] == "Save files automatically"
    assert not any(i["id"] == "autosave" for i in build_catalog(s, standard)["items"])
    assert build_catalog(s, cohort)["member"]["autosave"] is True
