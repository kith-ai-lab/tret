"""A chat run in a conversation where the member edited and saved a file is told
so (once, in the system prompt); without edits there is no such block."""
from __future__ import annotations

import sys
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest

EVALS = Path(__file__).parent / "evals"
if str(EVALS) not in sys.path:
    sys.path.insert(0, str(EVALS))

from golden_world import _replay_registry, build_world, install_sqlite_type_shims  # noqa: E402
from replay_provider import ReplayProvider, ScriptedCall, ScriptedTurn  # noqa: E402

from tret.db.models import Conversation, Finding, Run  # noqa: E402
from tret.engine.harness import HarnessEngine  # noqa: E402
from tret.providers.catalog import ModelCatalog  # noqa: E402
from tret.router_llm.priors import NoPriors  # noqa: E402

install_sqlite_type_shims()


@pytest.fixture
async def world(tmp_path):
    w = await build_world(tmp_path / "edits.db")
    try:
        yield w
    finally:
        await w.aclose()


async def _chat_run(
    world, *, edited: bool, turns: list[ScriptedTurn] | None = None, filename: str = "plan-v2.md"
) -> tuple[uuid.UUID, ReplayProvider]:
    harness_id = await world.create_harness(tool_names=["lookup_dataset"], max_iterations=4)
    async with world.session_factory() as db:
        conv = Conversation(project_id=world.project_id, harness_id=harness_id)
        db.add(conv)
        await db.flush()
        earlier = Run(
            project_id=world.project_id, harness_id=harness_id, task_type="chat",
            conversation_id=conv.id, created_by=world.user_id, status="completed",
        )
        db.add(earlier)
        await db.flush()
        if edited:
            db.add(
                Finding(
                    run_id=earlier.id, project_id=world.project_id, pack_id=None, schema_slug="connected_write",
                    subject={}, provenance={}, status="approved",
                    payload={
                        "saved_from": "chat_save", "filename": filename, "edited_by_member": True,
                        "edited_from": {"message": 1, "fence": 0},
                        "upload": {"status": "uploaded", "path": f"Docs/Week 3/tret/{filename}"},
                    },
                )
            )
        run = Run(
            project_id=world.project_id, harness_id=harness_id, task_type="chat",
            conversation_id=conv.id, created_by=world.user_id, task_input={"message": "tighten it"},
            pack_id=world.pack_id,
        )
        db.add(run)
        await db.commit()
        run_id = run.id
    provider = ReplayProvider(turns or [ScriptedTurn(text="ok")])
    engine = HarnessEngine(catalog=ModelCatalog(), priors=NoPriors())
    with patch("tret.engine.harness.ProviderRegistry", _replay_registry(provider)):
        await engine.execute(run_id)
    return run_id, provider


async def test_chat_run_with_a_member_edit_gets_the_block(world):
    run_id, provider = await _chat_run(world, edited=True)
    system = provider.calls[0].system
    assert "## Files the member edited" in system
    assert "Docs/Week 3/tret/plan-v2.md (edited from a block of your reply)" in system
    assert "read_connected_file" in system and "## Runtime" in system
    got = await world.read_back(run_id, provider=provider)
    assert "member_edits" in got.run.context_composition["by_kind"]


async def test_chat_run_without_edits_has_no_block(world):
    _run_id, provider = await _chat_run(world, edited=False)
    assert "Files the member edited" not in provider.calls[0].system


async def test_numbers_in_edited_file_names_are_not_evidence(world):
    """The member-edits note names files (`plan 2027 v2.md`); its digits must not
    make a figure in the reply look supported."""
    turns = [
        ScriptedTurn(tool_calls=[ScriptedCall(name="lookup_dataset", arguments={})]),
        ScriptedTurn(text="The plan targets 2027."),
        ScriptedTurn(text="The plan has no dated target."),  # after the repair nudge
    ]
    run_id, provider = await _chat_run(world, edited=True, turns=turns, filename="plan 2027 v2.md")
    assert any("plan 2027 v2.md" in c.system for c in provider.calls)
    got = await world.read_back(run_id, provider=provider)
    assert got.run.grounding["checked"] is True
    assert "2027" in " ".join(got.run.grounding["first_unsupported"])
