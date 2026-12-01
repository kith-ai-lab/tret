"""Cohort round 2, engine side: web tools on the cohort chat harness, Stop that
really stops a run, a no-tools continuation turn, and the runtime model line."""
from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

EVALS = Path(__file__).parent / "evals"
if str(EVALS) not in sys.path:
    sys.path.insert(0, str(EVALS))

from golden_world import GOLDEN_MODEL, _replay_registry, build_world, install_sqlite_type_shims  # noqa: E402
from replay_provider import ReplayProvider, ScriptedCall, ScriptedTurn  # noqa: E402
from sqlalchemy import select  # noqa: E402

import tret.engine.harness as harness_module  # noqa: E402
from tret.db.models import Harness, Workspace  # noqa: E402
from tret.engine.harness import HarnessEngine  # noqa: E402
from tret.providers.base import TextDelta, ToolCall, ToolCallComplete, TurnComplete, Usage  # noqa: E402
from tret.providers.catalog import ModelCatalog  # noqa: E402
from tret.router_llm.priors import NoPriors  # noqa: E402
from tret.services.workspace import seed_chat_harness  # noqa: E402

install_sqlite_type_shims()


@pytest.fixture
async def world(tmp_path):
    w = await build_world(tmp_path / "round2.db")
    try:
        yield w
    finally:
        await w.aclose()


async def _set_edition(world, edition: str) -> None:
    async with world.session_factory() as db:
        ws = await db.get(Workspace, world.workspace_id)
        ws.settings = {**(ws.settings or {}), "edition": edition}
        await db.commit()


async def _chat_tools(world) -> list[str]:
    async with world.session_factory() as db:
        h = (
            await db.execute(
                select(Harness).where(
                    Harness.workspace_id == world.workspace_id, Harness.task_profile == "chat"
                )
            )
        ).scalars().first()
        return list(h.tool_names or [])


# ── 1. web tools on the cohort chat harness ───────────────────────────────────
@pytest.mark.parametrize("edition,expected", [("cohort", True), ("standard", False)])
async def test_chat_harness_seed_and_backfill_web_tools(world, edition, expected):
    await _set_edition(world, edition)
    async with world.session_factory() as db:
        await seed_chat_harness(db, world.workspace_id)
        await db.commit()
    tools = await _chat_tools(world)
    assert ("web_search" in tools and "fetch_url" in tools) is expected
    assert "capture_source" not in tools and "capture_filing" not in tools

    # Backfill (a harness seeded before the web tools existed: no marker yet):
    # strip them, run the seed again, cohort gets them back.
    async with world.session_factory() as db:
        h = (
            await db.execute(select(Harness).where(Harness.task_profile == "chat"))
        ).scalars().first()
        h.tool_names = [n for n in h.tool_names if n not in ("web_search", "fetch_url")]
        ws = await db.get(Workspace, world.workspace_id)
        ws.settings = {k: v for k, v in (ws.settings or {}).items() if k != "chat_web_tools_seeded"}
        await db.commit()
        await seed_chat_harness(db, world.workspace_id)
        await db.commit()
    tools = await _chat_tools(world)
    assert ("web_search" in tools and "fetch_url" in tools) is expected


async def test_removed_web_tools_stay_removed_after_another_boot(world):
    await _set_edition(world, "cohort")
    async with world.session_factory() as db:
        await seed_chat_harness(db, world.workspace_id)
        await db.commit()
    assert "web_search" in await _chat_tools(world)  # fresh seed offered them (and set the marker)
    async with world.session_factory() as db:
        h = (await db.execute(select(Harness).where(Harness.task_profile == "chat"))).scalars().first()
        h.tool_names = [n for n in h.tool_names if n not in ("web_search", "fetch_url")]
        await db.commit()
    for _ in range(2):  # two more boots
        async with world.session_factory() as db:
            await seed_chat_harness(db, world.workspace_id)
            await db.commit()
    tools = await _chat_tools(world)
    assert "web_search" not in tools and "fetch_url" not in tools
    assert "import_table" in tools  # the other cohort tools are untouched


# ── 2. Stop ───────────────────────────────────────────────────────────────────
class _SlowProvider(ReplayProvider):
    """Streams 100 text deltas 50 ms apart, then a tool call."""

    def __init__(self):
        super().__init__([ScriptedTurn(text="unused")])
        self.sent = 0

    async def stream(self, **kw):
        self.calls.append(None)  # keep `calls` length honest for the base class
        for _ in range(100):
            await asyncio.sleep(0.05)
            self.sent += 1
            yield TextDelta("word ")
        yield ToolCallComplete(ToolCall(id="c1", name="lookup_dataset", arguments={}))
        yield TurnComplete(usage=Usage(input_tokens=500, output_tokens=100), stop_reason="tool_use")


async def _run_engine(world, engine, provider, *, task_type="freeform", task_input=None, tools=None):
    harness_id = await world.create_harness(tool_names=tools or ["lookup_dataset"], max_iterations=6)
    run_id = await world.create_run(
        harness_id=harness_id, task_type=task_type, task_input=task_input or {"message": "go"}
    )
    with patch("tret.engine.harness.ProviderRegistry", _replay_registry(provider)):
        await engine.execute(run_id)
    return run_id


async def test_cancel_mid_stream_ends_the_run_promptly_and_books_usage(world):
    engine = HarnessEngine(catalog=ModelCatalog(), priors=NoPriors())
    provider = _SlowProvider()
    started = time.monotonic()

    async def stop_soon():
        await asyncio.sleep(0.4)
        for rid in list(engine._live):
            engine.cancel(rid)

    stopper = asyncio.create_task(stop_soon())
    run_id = await _run_engine(world, engine, provider)
    await stopper
    assert time.monotonic() - started < 3
    assert provider.sent < 30  # abandoned, not read out to the end
    got = await world.read_back(run_id, provider=provider)
    assert got.run.status == "cancelled"
    assert got.run.output_tokens > 0  # the streamed prefix was booked (estimated)
    assert got.run.cost_usd is not None


async def test_cancel_before_a_tool_call_skips_it_and_the_rest(world):
    engine = HarnessEngine(catalog=ModelCatalog(), priors=NoPriors())
    provider = ReplayProvider(
        [
            ScriptedTurn(
                text="looking",
                tool_calls=[
                    ScriptedCall("lookup_dataset", {"dataset": "hazard_scores", "filters": {}}),
                    ScriptedCall("lookup_dataset", {"dataset": "hazard_scores", "filters": {"a": 1}}),
                ],
            )
        ]
    )
    executed: list[str] = []
    real = harness_module.execute_tool

    async def spy(ctx, spec, arguments):
        executed.append(spec.name)
        engine.cancel(ctx.run_id)  # Stop pressed while the first tool runs
        return await real(ctx, spec, arguments)

    with patch.object(harness_module, "execute_tool", spy):
        run_id = await _run_engine(world, engine, provider)
    got = await world.read_back(run_id, provider=provider)
    assert got.run.status == "cancelled"
    assert executed == ["lookup_dataset"]  # the second call never ran
    tool_msgs = [m for m in got.run.messages if m.get("role") == "tool"]
    assert len(tool_msgs) == 2  # every call still has a result: the transcript replays
    assert len(provider.calls) == 1


# ── 3. no tools ───────────────────────────────────────────────────────────────
async def test_no_tools_flag_sends_the_provider_no_tools(world):
    engine = HarnessEngine(catalog=ModelCatalog(), priors=NoPriors())
    provider = ReplayProvider([ScriptedTurn(text="and then the rest.")])
    await _run_engine(
        world, engine, provider, task_input={"message": "go", "_no_tools": True},
        tools=["lookup_dataset", "web_search"],
    )
    assert provider.calls[0].tool_names == []
    provider2 = ReplayProvider([ScriptedTurn(text="ok")])
    await _run_engine(world, engine, provider2, tools=["lookup_dataset"])
    assert "lookup_dataset" in provider2.calls[0].tool_names


# ── 4. runtime model line ─────────────────────────────────────────────────────
async def test_chat_system_prompt_names_the_chosen_model(world):
    engine = HarnessEngine(catalog=ModelCatalog(), priors=NoPriors())
    provider = ReplayProvider([ScriptedTurn(text="hi")])
    run_id = await _run_engine(world, engine, provider, task_type="chat")
    system = provider.calls[0].system
    assert "## Runtime" in system and f"`{GOLDEN_MODEL}`" in system
    got = await world.read_back(run_id, provider=provider)
    kinds = got.run.context_composition["by_kind"]
    assert "runtime" in kinds  # accounted like every other block


async def test_non_chat_run_has_no_runtime_line(world):
    engine = HarnessEngine(catalog=ModelCatalog(), priors=NoPriors())
    provider = ReplayProvider([ScriptedTurn(text="hi")])
    await _run_engine(world, engine, provider, task_type="freeform")
    assert "## Runtime" not in provider.calls[0].system


# ── 5. review fixes ───────────────────────────────────────────────────────────
class _CancelBeforeTextProvider(ReplayProvider):
    """Stop lands during a long reasoning phase: the first event arrives only
    after the run is already cancelled, before any text."""

    def __init__(self, engine):
        super().__init__([ScriptedTurn(text="unused")])
        self.engine = engine

    async def stream(self, **kw):
        self.calls.append(None)
        for rid in list(self.engine._live):
            self.engine.cancel(rid)
        yield TextDelta("never read")
        yield TurnComplete(usage=Usage(input_tokens=500, output_tokens=100), stop_reason="end_turn")


async def test_stop_before_the_first_text_still_books_an_input_estimate(world):
    engine = HarnessEngine(catalog=ModelCatalog(), priors=NoPriors())
    provider = _CancelBeforeTextProvider(engine)
    run_id = await _run_engine(world, engine, provider)
    got = await world.read_back(run_id, provider=provider)
    assert got.run.status == "cancelled"
    assert got.run.input_tokens > 0
    assert got.run.output_tokens == 0
    assert got.run.cost_usd is not None


async def test_skipped_tool_calls_publish_a_tool_result_event(world):
    engine = HarnessEngine(catalog=ModelCatalog(), priors=NoPriors())
    provider = ReplayProvider(
        [
            ScriptedTurn(
                text="looking",
                tool_calls=[
                    ScriptedCall("lookup_dataset", {"dataset": "hazard_scores", "filters": {}}),
                    ScriptedCall("lookup_dataset", {"dataset": "hazard_scores", "filters": {"a": 1}}),
                ],
            )
        ]
    )
    real = harness_module.execute_tool

    async def spy(ctx, spec, arguments):
        engine.cancel(ctx.run_id)
        return await real(ctx, spec, arguments)

    with patch.object(harness_module, "execute_tool", spy):
        run_id = await _run_engine(world, engine, provider)
    got = await world.read_back(run_id, provider=provider)
    results = [e for e in got.events if e.type == "tool_result"]
    assert len(results) == 2  # the executed call and the skipped one
    assert results[1].data.get("skipped") is True and results[1].data["error"] is True


def test_runtime_line_says_who_chose_the_model():
    from tret.engine.context import runtime_block

    assert "picked by Tret's router" in runtime_block("m/x").text
    pinned = runtime_block("m/x", pinned=True).text
    assert "router" not in pinned and "chosen for this message" in pinned
