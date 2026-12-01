"""Cohort changes (2026-12): no datasets or vetted methods in the cohort, and a
member can accept a file Tret saved as a source for later sessions."""
from __future__ import annotations

import types
import uuid

import pytest
from fastapi import HTTPException

from tests import test_learning_files as base
from tests.evals.replay_provider import ReplayProvider, ScriptedTurn
from tests.test_learning_final_fixes import _tool_call_pair
from tests.test_learning_run_loop import world  # noqa: F401  (fixture)
from tret.api import accepted_files
from tret.db.models import Document, Finding, Workspace
from tret.engine import context as context_module
from tret.engine import tools as tools_module
from tret.engine.context import COHORT_GUIDANCE, assemble_context
from tret.engine.grounding import evidence_numbers

env = base.env  # disposable sqlite tret (cohort workspace, one project, one run)


# ── A: datasets and vetted methods are off in the cohort ─────────────────────
async def _set_edition(world, edition):  # noqa: F811
    from tret.db.models import Workspace as W

    async with world.session_factory() as db:
        ws = await db.get(W, world.workspace_id)
        ws.settings = {**(ws.settings or {}), "edition": edition}
        await db.commit()


async def _run(world, tools):  # noqa: F811
    provider = ReplayProvider([ScriptedTurn(text="ok")])
    harness_id = await world.create_harness(tool_names=tools, max_iterations=4)
    result = await world.run(
        provider=provider, harness_id=harness_id, task_type="freeform", task_input={"message": "hello"}
    )
    return result, provider


async def test_cohort_run_has_neither_dataset_nor_method_tool(world):  # noqa: F811
    await _set_edition(world, "cohort")
    result, provider = await _run(world, ["lookup_dataset", "run_method", "read_document"])
    offered = provider.calls[0].tool_names
    assert "lookup_dataset" not in offered and "run_method" not in offered
    assert "read_document" in offered
    assert any(
        {"lookup_dataset", "run_method"} <= set(e.data["tools"]) and e.data["reason"] == "edition_or_operator"
        for e in result.events_of("tools_withheld")
    )


async def test_standard_run_keeps_dataset_and_method_tools(world):  # noqa: F811
    await _set_edition(world, "standard")
    _, provider = await _run(world, ["lookup_dataset", "run_method"])
    offered = provider.calls[0].tool_names
    assert "lookup_dataset" in offered and "run_method" in offered


def test_cohort_guidance_no_longer_mentions_datasets_or_methods():
    for word in ("lookup_dataset", "run_method", "facility_inventory", "import_table"):
        assert word not in COHORT_GUIDANCE
    assert "run_analysis" in COHORT_GUIDANCE


def _prompt(cohort: bool, task_type: str = "chat", web: bool = True) -> str:
    harness = types.SimpleNamespace(system_prompt_extra=None, name="h")
    return assemble_context(
        harness, None, task_type, {}, web_tools_enabled=web, cohort=cohort, unvetted_analysis=True
    ).system


def test_cohort_prompt_never_steers_towards_datasets():
    cohort = _prompt(True)
    for word in ("lookup_dataset", "run_method", "dataset tools", "Datasets are vetted"):
        assert word not in cohort
    standard = _prompt(False)
    assert "lookup_dataset" in standard and "dataset tools" in standard
    assert context_module.CHAT_PREAMBLE in standard


# ── B: accept a saved file as a source ───────────────────────────────────────
def _wctx(workspace_id):
    return types.SimpleNamespace(id=workspace_id)


async def _saved(env, item_id="ITEM-1", status="uploaded", project=None):
    f = Finding(
        run_id=env.run.id,
        project_id=(project or env.project).id,
        schema_slug="connected_write",
        subject={"filename": "w1.md"},
        payload={"filename": "w1.md", "upload": {"status": status, "item_id": item_id, "path": "tret/w1.md"}},
        provenance={},
        status="approved",
    )
    env.db.add(f)
    await env.db.commit()
    return f


async def _accept(env, f, ws=None, user=None):
    return await accepted_files.accept_file(
        f.id, user or env.user, _wctx((ws or env.ws).id), env.db
    )


async def test_accept_and_unaccept_round_trip(env):
    f = await _saved(env)
    out = await _accept(env, f)
    assert out["accepted"] and out["accepted_by"] == "m@example.com" and out["accepted_at"]
    await env.db.refresh(f)
    assert f.payload["accepted_as_input"]["by"] == "m@example.com"
    assert f.payload["upload"]["item_id"] == "ITEM-1"  # rest of the record untouched
    listed = await accepted_files.accepted_states(str(f.id), env.user, _wctx(env.ws.id), env.db)
    assert listed[str(f.id)]["accepted"] is True
    out = await accepted_files.unaccept_file(f.id, env.user, _wctx(env.ws.id), env.db)
    assert out["accepted"] is False and out["accepted_by"] is None
    await env.db.refresh(f)
    assert "accepted_as_input" not in f.payload


async def test_accept_is_workspace_scoped_and_needs_a_saved_file(env):
    other = Workspace(name="Other", settings={})
    env.db.add(other)
    await env.db.flush()
    f = await _saved(env)
    for call in (
        lambda: _accept(env, f, ws=other),
        lambda: accepted_files.unaccept_file(f.id, env.user, _wctx(other.id), env.db),
        lambda: accepted_files.accept_file(uuid.uuid4(), env.user, _wctx(env.ws.id), env.db),
    ):
        with pytest.raises(HTTPException) as e:
            await call()
        assert e.value.status_code == 404
    # another workspace sees nothing of it in the batch lookup either
    assert await accepted_files.accepted_states(str(f.id), env.user, _wctx(other.id), env.db) == {}
    # a file that never reached the folder cannot be accepted
    failed = await _saved(env, item_id="X", status="failed")
    with pytest.raises(HTTPException) as e:
        await _accept(env, failed)
    assert e.value.status_code == 409


def _ctx(env):
    return types.SimpleNamespace(db=env.db, workspace_id=env.ws.id)


def _doc(env, item_id="ITEM-1", path="Site/Docs/tret/w1.md"):
    return Document(
        project_id=env.project.id, filename="w1.md", content_type="text/markdown", byte_size=1,
        storage_path="x", sha256="s", extracted_text="t", source_kind="connected",
        meta={"path": path, "item_id": item_id},
    )


async def test_written_by_tret_follows_acceptance(env):
    f = await _saved(env)
    doc = _doc(env)
    assert await tools_module._written_by_tret(_ctx(env), doc) is True
    await _accept(env, f)
    assert await tools_module._written_by_tret(_ctx(env), doc) is False
    # an accepted file elsewhere in the tree is not affected by other items' acceptance
    assert await tools_module._written_by_tret(_ctx(env), _doc(env, item_id="OTHER")) is True
    await accepted_files.unaccept_file(f.id, env.user, _wctx(env.ws.id), env.db)
    assert await tools_module._written_by_tret(_ctx(env), doc) is True
    # draft_file documents are never evidence, accepted or not
    draft = _doc(env)
    draft.source_kind = "generated"
    await _accept(env, f)
    assert await tools_module._written_by_tret(_ctx(env), draft) is True


async def test_a_number_from_an_accepted_file_counts_as_evidence(env):
    f = await _saved(env)
    doc = _doc(env)
    text = "Scope 2 total 48213 tCO2e"

    async def read(ctx):
        out = text
        return f"{tools_module.GENERATED_MARKER}\n{out}" if await tools_module._written_by_tret(ctx, doc) else out

    def evidence(content):
        msgs = _tool_call_pair("read_connected_file", {"item_ref": "m365:d:ITEM-1"}, content)
        return evidence_numbers(system="", messages=msgs, task_input={})

    assert "48213" not in evidence(await read(_ctx(env)))
    await _accept(env, f)
    assert "48213" in evidence(await read(_ctx(env)))


def test_guidance_without_the_analysis_lane_does_not_point_at_it():
    assert "run_analysis" not in context_module.COHORT_GUIDANCE_NO_ANALYSIS
