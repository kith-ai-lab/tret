"""Golden runs for the loop's own guardrails, as opposed to a task's output.

`test_golden_runs.py` locks in what a *successful* run produces.  These lock in
what the engine does when a run goes wrong in a way the model cannot fix:

* a provider that dies mid-stream still leaves the turn it was in on the record;
* the iteration ceiling does not throw away a verdict that was already recorded;
* a task type nobody declared is refused instead of quietly run as freeform;
* delegation is bounded, so a pack task that can delegate cannot start an
  unbounded chain of runs.

Each drives the real engine through the real world fixture; only the model and
(for the ceiling scenario) the harness's own limits are scripted.
"""
from __future__ import annotations

import asyncio
import re
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from golden_world import GOLDEN_MODEL, _replay_registry, build_world
from replay_provider import ProviderCall, ReplayProvider, ScriptedCall, ScriptedTurn
from sqlalchemy import select
from test_golden_runs import GAP_SITE, PERIL, SITE, divergence_happy_script, run_happy_path

import tret.engine.harness as harness_module
from tret.adaptive import DEFAULT_CONTEXT_HEADROOM
from tret.db.models import Document, Harness, Project, Run, RunOutcome
from tret.engine.harness import HarnessEngine
from tret.engine.supervisor import KIND_SWITCH, Intervention
from tret.engine.tools import MAX_DELEGATION_DEPTH
from tret.packs.links import set_harness_packs
from tret.packs.loader import install_pack
from tret.providers.base import TextDelta, ToolCall, ToolCallComplete, TurnComplete, Usage
from tret.providers.catalog import ModelCatalog
from tret.services.transcript import ENGINE_NUDGE_KEY, NUDGE_GROUNDING
from tret.router_llm.priors import NoPriors
from tret.router_llm.prompts import ROUTING_PROMPT_VERSION
from tret.router_llm.router import RoutingDecision


def _legacy_grounding(grounding: dict) -> dict:
    """ without the Learning-round additions (,
    ), which test_learning_run_loop.py covers."""
    return {k: v for k, v in grounding.items() if k not in ("unsupported_detail", "unvetted", "from_earlier_turns", "skipped_code_blocks", "flagged")}


def _lookup(dataset: str, **filters) -> ScriptedCall:
    return ScriptedCall("lookup_dataset", {"dataset": dataset, "filters": filters})


# ── (a) a provider failure keeps the turn it happened in ──────────────────────
PARTIAL_TEXT = (
    "The vendor score is stale, so the forward-looking signal is the one to trust here"
)


async def test_a_midstream_provider_failure_keeps_the_streamed_text(world):
    """The failed turn's own words survive in the persisted transcript.

    They were streamed to the watching client, so dropping them left the stored
    transcript ending a turn earlier than what the operator saw — and the
    reasoning that ran into the failure is exactly what an audit of a failed run
    needs to read.
    """
    provider = ReplayProvider(
        [
            ScriptedTurn(
                text="Reading the vendor score.",
                tool_calls=[_lookup("hazard_scores", site_id=SITE, peril=PERIL)],
            ),
            ScriptedTurn(text=PARTIAL_TEXT, provider_error="503 upstream connection reset"),
        ]
    )
    result = await world.run(
        provider=provider,
        task_type="divergence_assessment",
        task_input={"site_id": SITE, "peril": PERIL},
    )

    assert result.run.status == "failed"
    assert "upstream connection reset" in result.run.error
    assert result.event_types[-1] == "error"

    # The partial turn is on the record, marked as partial and carrying the cause.
    last = result.run.messages[-1]
    assert last["role"] == "assistant"
    assert last["content"] == PARTIAL_TEXT
    assert last["meta"]["partial"] is True
    assert "upstream connection reset" in last["meta"]["provider_error"]

    # ...and the transcript stays replayable: no tool_call without a result.
    called = {c["id"] for m in result.run.messages for c in (m.get("tool_calls") or [])}
    answered = {m["tool_call_id"] for m in result.run.messages if m["role"] == "tool"}
    assert called == answered

    # Everything committed before the failure is still there, unchanged.
    assert [e.data["tool"] for e in result.events_of("tool_call")] == ["lookup_dataset"]
    assert result.findings == []


async def test_a_midstream_failure_books_an_estimated_cost_for_the_streamed_tokens(world):
    """The provider was paid for PARTIAL_TEXT even though the turn never finished.

    The ProviderError branch used to skip the accounting block entirely — a
    run could stream a full page of text, die, and post `cost_usd == 0`, with
    every one of those tokens paid to the provider and never metered. This
    books an ESTIMATE for exactly the turn that died, priced through the same
    catalog path a normal turn uses, and flagged so it is never mistaken for a
    confidently metered figure.
    """
    provider = ReplayProvider(
        [ScriptedTurn(text=PARTIAL_TEXT, provider_error="503 upstream connection reset")]
    )
    result = await world.run(
        provider=provider,
        task_type="freeform",
        task_input={"message": "Summarise the flood risk for this site."},
    )

    assert result.run.status == "failed"
    assert result.run.cost_usd > 0
    assert result.run.reported_cost_usd is not None
    assert result.run.reported_cost_usd > 0

    # Legible, not silently folded in as if it were metered: the one segment
    # this run used is on the record, and it says it is an estimate.
    timeline = result.run.model_timeline
    assert timeline and timeline[0]["estimated"] is True
    assert timeline[0]["output_tokens"] > 0  # PARTIAL_TEXT's own estimated size
    assert timeline[0]["cost_usd"] == float(result.run.cost_usd)
    # The dying turn never produced a TurnComplete to read a served_by off, and
    # nothing earlier in the segment did either — this is its only turn.
    assert timeline[0]["served_by"] is None

    last = result.run.messages[-1]
    assert last["content"] == PARTIAL_TEXT
    assert last["meta"]["estimated_usage"]["output_tokens"] > 0


async def test_a_midstream_failure_with_nothing_streamed_books_nothing_extra(world):
    """The other side of it: nothing streamed before the crash, nothing to book.

    A `ProviderError` on the very first byte (a connection refused, say) has no
    partial text and no tool calls to estimate from — booking a nonzero cost
    here would be inventing a number, not reading one off what happened.
    """
    provider = ReplayProvider([ScriptedTurn(text="", provider_error="connection refused")])
    result = await world.run(
        provider=provider,
        task_type="freeform",
        task_input={"message": "Anything at all."},
    )

    assert result.run.status == "failed"
    assert result.run.cost_usd == 0
    assert result.run.reported_cost_usd is None
    # The failed request has no usage to estimate, but retaining the attempt is
    # still important: it must remain explicitly unavailable and must not
    # inherit routing metadata from an earlier call.
    assert len(result.run.model_timeline) == 1
    record = result.run.model_timeline[0]["call_records"][-1]
    assert record["usage_status"] == "unavailable"
    assert record["served_by"] is None
    assert record["inference_geo"] is None
    assert record["reasoning_tokens"] is None
    # Only the user's own opening message is on the record — no assistant turn
    # to even consider partial, since nothing ever streamed back.
    assert len(result.run.messages) == 1
    assert result.run.messages[0]["role"] == "user"


async def test_a_midstream_failure_after_a_metered_turn_carries_forward_cache_read_tokens(world):
    """The wire prefix a dying turn sent is the same prefix its predecessor
    turn sent (nothing about the conversation-so-far changes except what got
    appended at the very end) — so the predecessor's own *metered*
    cache_read_tokens is the best proxy available for how much of the dying
    turn's prompt the provider actually served from cache too.

    Booking the whole wire as fresh `input_tokens` (cache_read_tokens=0, the
    old behavior) prices a cached prefix at CACHE_READ_MULTIPLIER's 10x markup
    for nothing, and that flows straight into `reported_cost_usd` — the
    billing column. This locks in that the carried-forward figure is used,
    and that it actually lowers the estimated turn's cost against what the
    naive (no-carry) estimate would have booked.
    """
    provider = ReplayProvider(
        [
            ScriptedTurn(
                text="Reading the vendor score.",
                tool_calls=[_lookup("hazard_scores", site_id=SITE, peril=PERIL)],
                cache_read_tokens=900,
                served_by="Anthropic",
            ),
            ScriptedTurn(text=PARTIAL_TEXT, provider_error="503 upstream connection reset"),
        ]
    )
    result = await world.run(
        provider=provider,
        task_type="divergence_assessment",
        task_input={"site_id": SITE, "peril": PERIL},
    )

    assert result.run.status == "failed"

    # The dying (second) turn's own estimate, as recorded on the transcript.
    last = result.run.messages[-1]
    est = last["meta"]["estimated_usage"]
    assert est["cache_read_tokens"] > 0, "the prior turn's metered cache reads must carry forward"

    # The segment's served_by survives the estimate: the dying turn has no
    # TurnComplete of its own to read one off, but the first turn's real
    # TurnComplete already set it, and the ProviderError path never clears it.
    timeline = result.run.model_timeline
    assert timeline and timeline[0]["served_by"] == "Anthropic"

    # Same total wire estimate either way — only the split between
    # `input_tokens` and `cache_read_tokens` changes — so pricing the naive
    # split (all of it fresh) against the actual split isolates exactly what
    # the carry-forward buys.
    model = ModelCatalog().get(result.run.model_used)
    naive_input_tokens = est["input_tokens"] + est["cache_read_tokens"]
    naive_cost = model.cost_usd(naive_input_tokens, est["output_tokens"], 0)
    actual_cost = model.cost_usd(est["input_tokens"], est["output_tokens"], est["cache_read_tokens"])
    assert actual_cost < naive_cost


async def test_a_healthy_single_segment_run_still_persists_its_served_by(world):
    """The ordinary case — one segment, no error, no switch — must not be the
    one case `served_by` gets dropped on.

    `_book_usage` used to persist `model_timeline` only when a run used more
    than one segment or booked an estimated turn — both of which are signs of
    trouble (a switch, or a mid-stream failure). A healthy single-segment
    OpenRouter run tripped neither, so `run.model_timeline` stayed unset and
    `services/outcomes.build_outcomes` had nothing to read a `served_by` off,
    even though the provider reported one on every turn. Endpoint priors were
    then built almost entirely from the unhealthy minority that happened to
    trip one of the other conditions, shrunk toward a mean that silently
    counted every unlabelled healthy run as having no opinion at all.
    """
    provider = ReplayProvider([ScriptedTurn(text="All done.", served_by="deepinfra/fp8")])
    result = await world.run(
        provider=provider,
        task_type="freeform",
        task_input={"message": "Say something short."},
    )

    assert result.run.status == "completed", result.run.error
    timeline = result.run.model_timeline
    assert timeline and timeline[0]["served_by"] == "deepinfra/fp8"

    async with world.session_factory() as db:
        rows = (
            (await db.execute(select(RunOutcome).where(RunOutcome.run_id == result.run.id)))
            .scalars()
            .all()
        )
    assert len(rows) == 1
    assert rows[0].served_by == "deepinfra/fp8"


# ── (b) the iteration ceiling does not discard a recorded verdict ─────────────
async def test_hitting_the_ceiling_after_recording_the_verdict_still_completed(world):
    """A recorded, validated verdict is output; the ceiling does not unmake it.

    Marking this run `failed` threw away a draft finding that is on disk and
    auditable — the runs list, an operator's filter and `run_harness_task` all
    then reported "this produced nothing" about a run that produced a verdict.
    """
    # A ceiling of 5 with a 5-turn script: the verdict lands on turn 4 and the
    # model keeps calling tools, so the loop runs out of iterations.
    harness_id = await world.create_harness(name="Ceiling Analyst", max_iterations=5)
    provider = ReplayProvider(
        [
            *divergence_happy_script()[:4],
            ScriptedTurn(
                text="Double-checking the score once more.",
                tool_calls=[_lookup("hazard_scores", site_id=SITE, peril=PERIL)],
            ),
        ]
    )
    result = await world.run(
        provider=provider,
        harness_id=harness_id,
        task_type="divergence_assessment",
        task_input={"site_id": SITE, "peril": PERIL},
    )

    assert result.run.iterations == 5  # the ceiling really was reached
    assert result.provider.turns_played == 5
    assert result.run.status == "completed", result.run.error
    assert result.run.error is None
    assert result.finding.payload["verdict"] == "diverge_signal_higher"

    # It is still surfaced as a budget event, so hitting the ceiling is visible.
    warnings = [e.data for e in result.events_of("budget_warning")]
    assert warnings == [{"kind": "iterations", "iterations": 5, "budget": 5}]
    assert result.event_types[-1] == "done"
    assert result.events_of("done")[0].data["status"] == "completed"


async def test_hitting_the_ceiling_with_nothing_recorded_still_fails(world):
    """The other side of it: no verdict at the ceiling is a real failure."""
    harness_id = await world.create_harness(name="Looping Analyst", max_iterations=3)
    provider = ReplayProvider(
        [
            ScriptedTurn(
                text="Reading the score again.",
                tool_calls=[_lookup("hazard_scores", site_id=SITE, peril=PERIL)],
            )
        ]
        * 3
    )
    result = await world.run(
        provider=provider,
        harness_id=harness_id,
        task_type="divergence_assessment",
        task_input={"site_id": SITE, "peril": PERIL},
    )

    assert result.run.status == "failed"
    assert result.run.error == "Ran out of steps (3 of 3). Partial results kept."
    assert result.findings == []
    assert result.events_of("budget_warning") == []


# ── (b2) the same failing call, again and again, stops the run ────────────────
def _stuck_turn(**arguments) -> ScriptedTurn:
    """A turn that makes one lookup with an invented argument name: the
    argument pre-check refuses it with the same error every time."""
    return ScriptedTurn(
        text="Looking the score up.",
        tool_calls=[
            ScriptedCall(
                "lookup_dataset",
                {"dataset": "hazard_scores", "site": SITE, **arguments},
            )
        ],
    )


async def _outcome_error_kind(world, run_id) -> str | None:
    async with world.session_factory() as db:
        row = (
            await db.execute(select(RunOutcome).where(RunOutcome.run_id == run_id))
        ).scalar_one()
    return row.error_kind


async def test_the_same_failing_call_three_times_in_a_row_stops_the_run(world):
    """Kimi K3 repeated one failing call to the 40-iteration cap on 15 of 48
    disclosure targets (2026-11-09). The third identical failure in a row now
    ends the run, so the turns scripted after it are never played."""
    harness_id = await world.create_harness(name="Stuck Analyst", max_iterations=12)
    provider = ReplayProvider([_stuck_turn()] * 6)
    result = await world.run(
        provider=provider,
        harness_id=harness_id,
        task_type="divergence_assessment",
        task_input={"site_id": SITE, "peril": PERIL},
    )

    assert result.provider.turns_played == 3
    assert result.run.iterations == 3
    assert result.run.status == "failed"
    assert result.run.error == "stopped: 3 identical failing calls to lookup_dataset"
    assert result.run.routing["identical_failure_stop"] == {
        "tool": "lookup_dataset",
        "count": 3,
        "iteration": 3,
    }
    assert await _outcome_error_kind(world, result.run.id) == "repeated_failing_call"

    # The model is told on the call before the stop, and only then.
    errors = result.tool_errors
    assert len(errors) == 3
    warning = "the run stops here as failed"
    assert warning not in errors[0]["result"]
    assert warning in errors[1]["result"] and "failed 2 times in a row" in errors[1]["result"]
    tool_messages = [m for m in result.run.messages if m.get("role") == "tool"]
    assert warning in tool_messages[1]["content"]
    assert result.events_of("budget_warning") == []


async def test_a_stuck_call_after_the_verdict_keeps_the_verdict(world):
    """Like the iteration ceiling: a recorded, validated verdict is output, and
    stopping the loop afterwards does not unmake it."""
    harness_id = await world.create_harness(name="Stuck After Verdict", max_iterations=12)
    provider = ReplayProvider([*divergence_happy_script()[:4], *[_stuck_turn()] * 5])
    result = await world.run(
        provider=provider,
        harness_id=harness_id,
        task_type="divergence_assessment",
        task_input={"site_id": SITE, "peril": PERIL},
    )

    assert result.provider.turns_played == 7
    assert result.run.status == "completed", result.run.error
    assert result.run.error is None
    assert result.finding.payload["verdict"] == "diverge_signal_higher"
    assert result.run.routing["identical_failure_stop"]["count"] == 3
    assert result.events_of("done")[0].data["status"] == "completed"


async def test_a_different_call_in_between_starts_the_count_again(world):
    """Only failures in a row count: alternating two failing calls never trips
    the stop, so the run reaches its ceiling as it did before."""
    harness_id = await world.create_harness(name="Alternating Analyst", max_iterations=6)
    provider = ReplayProvider([_stuck_turn(), _stuck_turn(note="x")] * 3)
    result = await world.run(
        provider=provider,
        harness_id=harness_id,
        task_type="divergence_assessment",
        task_input={"site_id": SITE, "peril": PERIL},
    )

    assert result.provider.turns_played == 6
    assert result.run.status == "failed"
    assert result.run.error == "Ran out of steps (6 of 6). Partial results kept."
    assert "identical_failure_stop" not in (result.run.routing or {})
    assert all("the run stops here" not in e["result"] for e in result.tool_errors)


@pytest.mark.parametrize(
    ("setting", "turns_played", "error"),
    [
        (0, 5, "Ran out of steps (5 of 5). Partial results kept."),
        (4, 4, "stopped: 4 identical failing calls to lookup_dataset"),
        (1, 2, "stopped: 2 identical failing calls to lookup_dataset"),  # minimum 2
    ],
)
async def test_max_identical_failures_is_set_by_loop_config(world, setting, turns_played, error):
    harness_id = await world.create_harness(
        name=f"Stuck Analyst {setting}",
        max_iterations=5,
        loop_config_extra={"max_identical_failures": setting},
    )
    provider = ReplayProvider([_stuck_turn()] * 5)
    result = await world.run(
        provider=provider,
        harness_id=harness_id,
        task_type="divergence_assessment",
        task_input={"site_id": SITE, "peril": PERIL},
    )

    assert result.provider.turns_played == turns_played
    assert result.run.status == "failed"
    assert result.run.error == error


# ── (c) an undeclared task type is refused, not improvised ────────────────────
async def test_a_task_type_the_pack_never_declared_is_refused(world):
    """No pack declaration, no task: the engine must not invent one.

    It used to fabricate a `{"shape": "freeform"}` config, so a typo'd or
    uninstalled task type ran a full freeform turn — no task instructions, no
    output schema, no terminal tool — and then reported `completed`, which claims
    the requested assessment was performed.
    """
    provider = ReplayProvider([ScriptedTurn(text="Should never be asked anything.")])
    result = await world.run(
        provider=provider,
        task_type="divergence_assesment",  # one letter short of the real slug
        task_input={"site_id": SITE, "peril": PERIL},
    )

    assert result.run.status == "failed"
    assert "unknown_task_type: 'divergence_assesment'" in result.run.error
    assert "divergence_assessment" in result.run.error  # names what IS declared
    # Refused before the first token: no model call, no cost, no transcript.
    assert result.provider.turns_played == 0
    assert result.run.messages == []
    assert result.run.cost_usd == 0
    assert result.event_types == ["error"]


async def test_freeform_still_runs_without_a_pack_declaration(world):
    """The engine's own task types need no declaration — freeform still works."""
    provider = ReplayProvider([ScriptedTurn(text="Here is what I can say without tools.")])
    result = await world.run(
        provider=provider,
        task_type="freeform",
        task_input={"message": "Summarise what you know about the flood book."},
    )
    assert result.run.status == "completed", result.run.error


async def test_a_harness_tool_with_no_builtin_fails_the_run_rather_than_vanishing(world):
    """A stored tool name the engine cannot resolve is refused, never dropped.

    `api/harnesses.py` now rejects unknown names on write, so this can only be a
    harness row written before that validation existed (or one naming a tool the
    engine has since removed) — which is exactly the case that must not run. The
    engine used to filter the list down to what it could resolve, so the harness
    ran stripped of a capability its author declared and still reported
    `completed`. Created straight in the DB, bypassing the API, to reproduce it.
    """
    harness_id = await world.create_harness(
        tool_names=["read_document", "summarise_everything"], with_pack=False
    )
    provider = ReplayProvider([ScriptedTurn(text="Should never be asked anything.")])
    result = await world.run(
        provider=provider,
        harness_id=harness_id,
        task_type="freeform",
        task_input={"message": "Anything at all."},
    )

    assert result.run.status == "failed"
    assert "unknown_tool" in result.run.error
    assert "summarise_everything" in result.run.error
    assert "read_document" in result.run.error  # names what IS available
    # Refused before the first token: no model call, no cost, no transcript.
    assert result.provider.turns_played == 0
    assert result.run.messages == []
    assert result.run.cost_usd == 0
    assert result.event_types == ["error"]


# ── (d) delegation is bounded ─────────────────────────────────────────────────
DELEGATING_PACK_YAML = """\
pack: delegation-test
version: 0.1.0
display_name: Delegation Test
description: A one-task pack whose task can delegate to itself.
doctrine:
  - doctrine/01-rules.md
task_types:
  - slug: recursive_task
    display_name: Recursive task
    shape: freeform
    input_schema:
      subject_id: { type: string, description: "Anything" }
    tools: [run_harness_task]
    output_contract: Free text.
    instructions: Delegate this task to a specialist and report what came back.
"""


async def _delegating_world(tmp_path):
    pack_dir = tmp_path / "delegation-pack"
    (pack_dir / "doctrine").mkdir(parents=True)
    (pack_dir / "pack.yaml").write_text(DELEGATING_PACK_YAML)
    (pack_dir / "doctrine" / "01-rules.md").write_text("# Rules\n\nDelegate once.\n")
    return await build_world(tmp_path / "delegation.db", pack_dir=pack_dir)


class SelfDelegatingProvider(ReplayProvider):
    """Delegates once per conversation, then reports — at whatever depth it is.

    A fixed script cannot express this. Parent and child runs share one provider
    (the engine rebuilds its registry per run, and the patched registry hands out
    this instance), so their turns interleave and a positional script stops
    lining up. Deriving the turn from the conversation instead means every run in
    the chain behaves identically, which is exactly the runaway shape the depth
    ceiling has to stop.
    """

    def __init__(self) -> None:
        super().__init__([])

    async def stream(
        self,
        *,
        model,
        system,
        messages,
        tools,
        max_tokens,
        temperature,
        effort=None,
        session_id=None,
        provider_ignore=None,
    ):
        self.calls.append(
            ProviderCall(
                model=model,
                system=system,
                messages=list(messages),
                tool_names=[t.name for t in tools],
                max_tokens=max_tokens,
                temperature=temperature,
                provider_ignore=provider_ignore,
            )
        )
        usage = Usage(input_tokens=900, output_tokens=120)
        already_delegated = any(
            call.name == "run_harness_task" for m in messages for call in m.tool_calls
        )
        if already_delegated:
            yield TextDelta("Reporting what the specialist run returned.")
            yield TurnComplete(usage=usage, stop_reason="end_turn")
            return
        yield TextDelta("Delegating this on to a specialist.")
        yield ToolCallComplete(
            ToolCall(
                id=f"call-{len(self.calls)}",
                name="run_harness_task",
                arguments={
                    "task_type": "recursive_task",
                    "task_input": {"subject_id": "anything"},
                },
            )
        )
        yield TurnComplete(usage=usage, stop_reason="tool_use")


async def test_delegation_cannot_recurse_without_end(tmp_path):
    """A task type that can delegate to itself is bounded by the depth ceiling.

    Refusing chat/freeform task types is not what stops recursion: any pack task
    may list `run_harness_task`, so A can delegate to B, B to A, or — as here — a
    task to itself. Without a ceiling the first delegation starts a chain of runs
    that only ends when every run in it independently hits its own cost cap.
    """
    world = await _delegating_world(tmp_path)
    try:
        provider = SelfDelegatingProvider()
        result = await world.run(
            provider=provider,
            task_type="recursive_task",
            task_input={"subject_id": "anything"},
        )

        assert result.run.status == "completed", result.run.error

        # The chain is MAX_DELEGATION_DEPTH hops deep and then stops.
        async with world.session_factory() as db:
            runs = (await db.execute(select(Run).order_by(Run.created_at))).scalars().all()
        assert len(runs) == MAX_DELEGATION_DEPTH + 1
        assert [r.task_input.get("_delegation_depth", 0) for r in runs] == list(
            range(MAX_DELEGATION_DEPTH + 1)
        )
        assert all(r.status == "completed" for r in runs), [r.error for r in runs]

        # The deepest run was refused, in words it can act on...
        deepest = await world.read_back(runs[-1].id)
        refusals = [d for d in deepest.tool_results("run_harness_task") if d["error"]]
        assert len(refusals) == 1
        assert "Delegation limit reached" in refusals[0]["result"]
        assert f"ceiling is {MAX_DELEGATION_DEPTH}" in refusals[0]["result"]

        # ...and the delegation counter is engine bookkeeping: no prompt in the
        # whole chain shows it to the model.
        assert all(
            "_delegation_depth" not in (m.content or "")
            for call in provider.calls
            for m in call.messages
        )
    finally:
        await world.aclose()


async def test_delegation_finished_always_pairs_with_delegation_started(tmp_path, monkeypatch):
    """`run_harness_task` publishes `delegation_started` right after creating
    the child run, then hands it to `engine.execute()`. That call is not
    expected to raise — every ordinary run failure becomes a `failed` Run row
    instead — but the one path outside that (this forces `load_db_keys`,
    called at the very top of `execute()`, to blow up on the child's own call)
    must still leave a matching `delegation_finished` on the record, with
    "unknown" standing in for a status nothing was ever computed for. Before
    this fix, that publish sat after the result-building block, so an
    exception there left `delegation_started` with no finish at all.
    """
    world = await _delegating_world(tmp_path)
    try:
        engine = HarnessEngine(catalog=ModelCatalog(), priors=NoPriors())
        monkeypatch.setattr(harness_module, "_engine", engine)

        provider = SelfDelegatingProvider()
        harness_id = await world.create_harness(tool_names=["run_harness_task"])
        run_id = await world.create_run(
            harness_id=harness_id,
            task_type="recursive_task",
            task_input={"subject_id": "anything"},
        )

        import tret.services.credentials as credentials_module

        real_load_db_keys = credentials_module.load_db_keys
        calls = 0

        async def flaky_load_db_keys(db, workspace_id=None):
            nonlocal calls
            calls += 1
            if calls == 2:  # the parent's own call is first; this is the child's
                raise RuntimeError("boom: simulated credential store outage")
            return await real_load_db_keys(db, workspace_id)

        monkeypatch.setattr(credentials_module, "load_db_keys", flaky_load_db_keys)

        with patch("tret.engine.harness.ProviderRegistry", _replay_registry(provider)):
            # `execute_tool` (engine/tools.py) catches any tool bug, including
            # `run_harness_task` re-raising this, as an ordinary tool error —
            # so the *parent's* own `execute()` still returns normally.
            await engine.execute(run_id)

        result = await world.read_back(run_id, provider=provider)
        started = [e.data for e in result.events_of("delegation_started")]
        finished = [e.data for e in result.events_of("delegation_finished")]

        assert len(started) == 1
        assert len(finished) == 1
        assert finished[0]["child_run_id"] == started[0]["child_run_id"]
        assert finished[0]["status"] == "unknown"
        # No lineage left dangling despite the raise: `unregister_delegation`
        # runs in the same `finally` as the publish.
        assert not engine._parent_of
    finally:
        await world.aclose()


@pytest.mark.parametrize("task_type", ["chat", "freeform"])
async def test_delegation_still_refuses_the_generic_task_types(world, task_type):
    provider = ReplayProvider(
        [
            ScriptedTurn(
                text="Trying to delegate a chat turn.",
                tool_calls=[
                    ScriptedCall(
                        "run_harness_task",
                        {"task_type": task_type, "task_input": {}},
                    )
                ],
            ),
            ScriptedTurn(text="That is not delegable; answering directly."),
        ]
    )
    harness_id = await world.create_harness(
        name="Chat Harness", tool_names=["run_harness_task"]
    )
    result = await world.run(
        provider=provider,
        harness_id=harness_id,
        task_type="freeform",
        task_input={"message": "Delegate this."},
    )
    assert [e["tool"] for e in result.tool_errors] == ["run_harness_task"]
    assert "not chat/freeform" in result.tool_errors[0]["result"]


# ── (e) delegation searches every linked pack, not just the primary ───────────
SECOND_PACK_YAML = """\
pack: second-pack
version: 0.1.0
display_name: Second Pack
task_types:
  - slug: second_task
    display_name: Second task
    shape: freeform
    output_contract: Free text.
    instructions: Reply with a short confirmation. Do not call any tools.
"""


async def test_delegation_finds_a_harness_whose_second_linked_pack_declares_the_task_type(
    world, tmp_path
):
    """A harness may now link more than one pack (one harness, many packs).
    `run_harness_task` must search every pack a candidate harness links, not
    only its primary one, and the child run it creates must carry the
    *declaring* pack's id — here the harness's second-linked pack, not its
    primary (climate-risk, from `world.create_harness`'s default)."""
    second_pack_dir = tmp_path / "second-pack"
    second_pack_dir.mkdir()
    (second_pack_dir / "pack.yaml").write_text(SECOND_PACK_YAML)
    async with world.session_factory() as db:
        second_pack = await install_pack(db, second_pack_dir, world.workspace_id, world.project_id)

    harness_id = await world.create_harness(tool_names=["run_harness_task"])
    async with world.session_factory() as db:
        harness = await db.get(Harness, harness_id)
        # Primary pack stays climate-risk (position 0, from create_harness);
        # the pack that actually declares `second_task` is linked second.
        await set_harness_packs(db, harness, [world.pack_id, second_pack.id])
        await db.commit()

    provider = ReplayProvider(
        [
            ScriptedTurn(
                text="Delegating the second task.",
                tool_calls=[
                    ScriptedCall(
                        "run_harness_task",
                        {"task_type": "second_task", "task_input": {}},
                    )
                ],
            ),
            ScriptedTurn(text="Confirmed."),  # the child run's only turn
            ScriptedTurn(text="The specialist confirmed the second task."),
        ]
    )
    result = await world.run(
        provider=provider,
        harness_id=harness_id,
        task_type="freeform",
        task_input={"message": "Please delegate the second task."},
    )

    assert result.run.status == "completed", result.run.error
    assert result.tool_errors == []

    async with world.session_factory() as db:
        child = (
            await db.execute(select(Run).where(Run.task_type == "second_task"))
        ).scalars().one()
    assert child.harness_id == harness_id
    assert child.pack_id == second_pack.id  # the declaring pack, not the primary
    assert child.status == "completed"


# ── (f) `_cancelled` does not grow without bound ───────────────────────────────
async def test_cancelling_a_run_that_fails_before_start_still_clears_cancelled(world):
    """Before this fix, `_cancelled` was only ever discarded on the loop's
    *normal* finish (`_execute_inner`'s own happy path) — a run cancelled
    while it was still failing a pre-flight check (`_fail_before_start`: an
    unknown task type here) never reached that line, so its id sat in
    `_cancelled` forever. `POST /api/runs/{id}/cancel` (api/runs.py) never
    checks a run's status before calling `cancel()`, so nothing stops an
    operator's cancel click from racing a run that is about to fail this way.

    `world.run()` builds its own private engine per call and never hands it
    back, so this drives `HarnessEngine.execute` directly — same reason
    `test_delegation_cancel.py` does.
    """
    provider = ReplayProvider([ScriptedTurn(text="Should never be asked anything.")])
    engine = HarnessEngine(catalog=ModelCatalog(), priors=NoPriors())
    harness_id = await world.create_harness()
    run_id = await world.create_run(
        harness_id=harness_id,
        task_type="divergence_assesment",  # one letter short of the real slug
        task_input={"site_id": SITE, "peril": PERIL},
    )

    engine.cancel(run_id)  # races the run, before it ever reaches the loop
    assert engine._cancelled == {run_id}

    with patch("tret.engine.harness.ProviderRegistry", _replay_registry(provider)):
        await engine.execute(run_id)

    async with world.session_factory() as db:
        run = await db.get(Run, run_id)
    assert run.status == "failed"
    assert "unknown_task_type" in run.error
    assert provider.calls == []  # refused before the first token, as ever

    assert engine._cancelled == set()


async def test_cancellederror_during_guarded_finalize_still_clears_cancelled(world):
    """`execute()`'s own `finally` guards its energy-accounting finalize
    (`_stop_meter` / `_combine_segments` / `db.commit`) with a bare `except
    Exception`, which never sees a `CancelledError` (a `BaseException`) raised
    while awaiting inside that guard. Before the nested-`finally` fix, such a
    `CancelledError` would skip straight past `self._cancelled.discard(run_id)`
    and leak `run_id` into `_cancelled` forever, the same leak (g)'s sibling
    test covers for a pre-flight failure. This drives the same leak through
    the *finalize* guard instead, by making `_stop_meter` — the guard's first
    awaited call once a segment is live on `emissions.current_segment` — raise
    `CancelledError` directly.
    """
    from types import SimpleNamespace

    provider = ReplayProvider([ScriptedTurn(text="Should never be asked anything.")])
    engine = HarnessEngine(catalog=ModelCatalog(), priors=NoPriors())
    harness_id = await world.create_harness()
    run_id = await world.create_run(
        harness_id=harness_id,
        task_type="divergence_assesment",  # one letter short of the real slug
        task_input={"site_id": SITE, "peril": PERIL},
    )

    async def fake_execute_inner(db, run, emissions):
        emissions.current_segment = SimpleNamespace()  # a segment "still live"

    async def fake_stop_meter(segment, emissions):
        raise asyncio.CancelledError()

    engine._execute_inner = fake_execute_inner
    engine._stop_meter = fake_stop_meter

    engine.cancel(run_id)
    assert engine._cancelled == {run_id}

    with patch("tret.engine.harness.ProviderRegistry", _replay_registry(provider)):
        with pytest.raises(asyncio.CancelledError):
            await engine.execute(run_id)

    assert engine._cancelled == set()


# ── (g) document_ids: every document a run touches, not just what it started
# with ───────────────────────────────────────────────────────────────────────
async def test_a_document_materialised_mid_run_lands_on_the_persisted_run(
    world, tmp_path, monkeypatch
):
    """`ctx.document_ids` grows as tools pull new documents in mid-run
    (`read_connected_file`, `fetch_url`'s `store_snapshot`) but nothing ever
    wrote that back onto `run.document_ids` itself — `GET /api/runs/{id}`
    kept reporting only the run's initial attachments, silently dropping
    every document a tool materialised along the way. Drives
    `read_connected_file` through the real engine (real OAuth refresh, real
    Graph calls, respx-mocked) and checks the document it pulls in lands in
    the *persisted* run's `document_ids`, not just `ctx`'s in-memory copy.
    """
    import httpx
    import respx

    from tret.config import get_settings
    from tret.db.models import Document, WorkspaceConnection
    from tret.engine import extensions as extensions_module
    from tret.net import guard as net_guard
    from tret.services.connections import GRAPH_API_BASE
    from tret.services.credentials import get_fernet

    graph = GRAPH_API_BASE
    token_url = "https://login.microsoftonline.com/common/oauth2/v2.0/token"

    extensions_module._registry = None  # a stray registered gate must not leak in from another test
    monkeypatch.setenv("TRET_M365_CLIENT_ID", "m365-cid")
    monkeypatch.setenv("TRET_M365_CLIENT_SECRET", "m365-secret")
    get_settings.cache_clear()
    monkeypatch.setattr(get_settings(), "storage_dir", str(tmp_path / "storage"))

    async def _fake_resolve(host):
        return ("8.8.8.8",)

    monkeypatch.setattr(net_guard, "_resolve", _fake_resolve)

    async with world.session_factory() as db:
        db.add(
            WorkspaceConnection(
                workspace_id=world.workspace_id,
                provider="m365",
                account_label="person@example.com",
                encrypted_refresh_token=get_fernet().encrypt(b"stored-refresh-token"),
                granted_scopes=["offline_access", "Files.Read.All"],
                selected_resources={
                    "read": [{"drive_id": "drive-1", "label": "Finance", "kind": "site_drive"}]
                },
                status="active",
            )
        )
        await db.commit()

    harness_id = await world.create_harness(tool_names=["read_connected_file"], with_pack=False)
    provider = ReplayProvider(
        [
            ScriptedTurn(
                text="Reading the connected budget file.",
                tool_calls=[ScriptedCall("read_connected_file", {"item_ref": "m365:drive-1:item-1"})],
            ),
            ScriptedTurn(text="The Q3 budget is on file, as read from the connected drive."),
        ]
    )

    with respx.mock(assert_all_called=True) as mock:
        mock.post(token_url).mock(
            return_value=httpx.Response(200, json={"access_token": "m365-access-token", "expires_in": 3600})
        )
        mock.get(f"{graph}/drives/drive-1/items/item-1").mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": "item-1",
                    "name": "Q3 Budget.csv",
                    "size": 8,
                    "eTag": '"etag-1"',
                    "webUrl": "https://contoso.sharepoint.com/Q3%20Budget.csv",
                    "lastModifiedDateTime": "2026-08-01T00:00:00Z",
                    "file": {"mimeType": "text/csv"},
                    "parentReference": {"driveId": "drive-1", "path": "/drives/drive-1/root:/Reports"},
                },
            )
        )
        mock.get(f"{graph}/drives/drive-1/items/item-1/content").mock(
            return_value=httpx.Response(200, content=b"a,b\n1,2\n")
        )
        result = await world.run(
            provider=provider,
            harness_id=harness_id,
            task_type="freeform",
            task_input={"message": "Summarise the Q3 budget from the connected drive."},
        )

    assert result.run.status == "completed", result.run.error
    async with world.session_factory() as db:
        doc = (
            (await db.execute(select(Document).where(Document.project_id == world.project_id)))
            .scalars()
            .one()
        )
    assert doc.source_kind == "connected"
    # The run started with no attachments (`create_run`'s default
    # `document_ids=[]`) — this document was only ever known to
    # `ctx.document_ids` until the harness wrote it back at completion.
    assert doc.id in result.run.document_ids


# ── (e) provider_ignore is forwarded for the routed model, and only that model ──
# `RoutingDecision.route()` (router_llm/router.py) is where `provider_ignore` is
# computed from evidence; that is tested directly, and offline, in
# test_router_provider_ignore.py. What is under test here is the harness's own
# half: the `provider.stream()` call (engine/harness.py) reads it off
# `run.routing` and forwards it, but only while the live segment's model is
# still the one that decision chose — `ModelRouter.route()` itself is patched
# to hand back a fixed decision, the same technique test_model_switch.py uses
# for `assess()`, so the evidence-shaped `provider_ignore` here does not
# depend on any real track record existing.
def _forced_decision(candidates: list[str], chosen_model: str, provider_ignore: list[str]):
    return RoutingDecision(
        router_model=None,
        routing_prompt_version=ROUTING_PROMPT_VERSION,
        candidates=candidates,
        chosen_model=chosen_model,
        reasoning="forced for this test",
        provider_ignore=provider_ignore,
    )


async def test_harness_forwards_provider_ignore_while_the_run_stays_on_its_routed_model(world):
    catalog = ModelCatalog()
    models = [m for m in catalog.all(curated_only=True) if m.supports_tools][:2]
    chosen, other = models[0], models[1]
    decision = _forced_decision([chosen.id, other.id], chosen.id, ["bad-endpoint"])

    harness_id = await world.create_harness(
        model_policy={"mode": "auto", "allowed": [chosen.id, other.id]},
    )
    provider = ReplayProvider(divergence_happy_script())

    with patch("tret.engine.harness.ModelRouter.route", AsyncMock(return_value=decision)):
        result = await world.run(
            provider=provider,
            harness_id=harness_id,
            task_type="divergence_assessment",
            task_input={"site_id": SITE, "peril": PERIL},
        )

    assert result.run.status == "completed", result.run.error
    assert result.run.routing["chosen_model"] == chosen.id
    assert result.run.routing["provider_ignore"] == ["bad-endpoint"]
    assert provider.calls, "the script should have driven at least one call"
    assert all(c.provider_ignore == ["bad-endpoint"] for c in provider.calls)


async def test_harness_withholds_provider_ignore_once_the_run_has_switched_models(world):
    """After a supervisor switch, the original decision's `provider_ignore` was
    computed for the model it chose, not the one the run is now on — stale
    evidence for a different model's endpoints, so the harness must not keep
    sending it once `model_info.id` no longer matches `run.routing
    ["chosen_model"]` (see the `provider.stream()` call in engine/harness.py).
    """
    catalog = ModelCatalog()
    models = [m for m in catalog.all(curated_only=True) if m.supports_tools][:2]
    original, target = models[0], models[1]
    decision = _forced_decision([original.id, target.id], original.id, ["bad-endpoint"])

    harness_id = await world.create_harness(
        model_policy={"mode": "auto", "allowed": [original.id, target.id]},
        max_iterations=16,
    )
    provider = ReplayProvider(divergence_happy_script())

    calls = {"n": 0}

    def fake_assess(state, *, candidates, priors=None):
        calls["n"] += 1
        other = next((m for m in candidates if m.id != state.model.id), None)
        if calls["n"] == 2 and other is not None:
            return Intervention(
                kind=KIND_SWITCH,
                target=other,
                reason="capability_stall",
                detail="forced by the test",
                evidence={"from": state.model.id, "to": other.id},
            )
        return Intervention()

    with (
        patch("tret.engine.harness.ModelRouter.route", AsyncMock(return_value=decision)),
        patch("tret.engine.harness.assess", side_effect=fake_assess),
    ):
        result = await world.run(
            provider=provider,
            harness_id=harness_id,
            task_type="divergence_assessment",
            task_input={"site_id": SITE, "peril": PERIL},
        )

    assert result.run.status == "completed", result.run.error
    assert result.run.routing["chosen_model"] == original.id
    assert result.run.routing["switches"], "the run should have switched models"

    before_switch = provider.calls[0]
    after_switch = provider.calls[-1]
    assert before_switch.provider_ignore == ["bad-endpoint"]
    assert after_switch.provider_ignore is None


# ── (f) a forced switch pass respects KEEP_RECENT_ITERATIONS ──────────────────
# Regression for a bug an Opus review caught: the tool-result `Msg` the engine
# builds after every tool call carried `meta={"error": is_error}` with no
# `iteration` — so `plan_compaction`'s `KEEP_RECENT_ITERATIONS` protection
# (engine/compaction.py) read every tool result as iteration 0 and the
# "recent" cutoff (always > 0 once a run is old enough to compact at all)
# never matched anything. In practice this meant the forced pass on a model
# switch's first turn (`compact_before_next_turn`) could elide a document read
# from just one iteration earlier and hand the new model nothing but a marker
# for material it still needed. Fixed by stamping the iteration onto that meta
# dict; this is the engine-level proof the recency boundary now actually
# holds, as distinct from `tests/test_compaction.py`'s pure-function coverage
# of `plan_compaction` itself (which was never wrong — it always read whatever
# iteration a message's `meta` claimed, it just never got a real one).
_RECENCY_BULK = "Detail the engine must not elide too eagerly. " * 20  # > MIN_ELIDABLE_CHARS


async def test_a_forced_switch_pass_protects_the_immediately_preceding_iteration(world):
    """Five `read_document` calls, one per iteration, then a switch forced
    right after the fifth. `KEEP_RECENT_ITERATIONS == 3`, so the forced pass on
    the new segment's first turn (iteration 6) cuts off at iteration 3: the
    iteration-5 read is recent enough to stay protected, while the iteration-1
    read is old enough to be elided.
    """
    catalog = ModelCatalog()
    models = [m for m in catalog.all(curated_only=True) if m.supports_tools][:2]
    documents = [
        await world.create_document(filename=f"doc-{i}.txt", text=f"DOC {i}\n{_RECENCY_BULK}")
        for i in range(5)
    ]
    harness_id = await world.create_harness(
        name="Compaction Recency Guard",
        model_policy={"mode": "auto", "allowed": [m.id for m in models]},
        tool_names=["read_document"],
        max_iterations=16,
    )
    provider = ReplayProvider(
        [
            ScriptedTurn(
                text=f"Reading document {i}.",
                tool_calls=[ScriptedCall("read_document", {"document_id": str(documents[i])})],
            )
            for i in range(5)
        ]
        + [ScriptedTurn(text="Nothing further to read.")]
    )
    calls = {"n": 0}

    def fake_assess(state, *, candidates, priors=None):
        calls["n"] += 1
        other = next((m for m in candidates if m.id != state.model.id), None)
        if calls["n"] == 5 and other is not None:
            return Intervention(
                kind=KIND_SWITCH,
                target=other,
                reason="capability_stall",
                detail="forced by the test",
                evidence={"from": state.model.id, "to": other.id},
            )
        return Intervention()

    with patch("tret.engine.harness.assess", side_effect=fake_assess):
        result = await world.run(
            provider=provider,
            harness_id=harness_id,
            task_type="freeform",
            task_input={"message": "Read every document, in order."},
            document_ids=documents,
        )

    assert result.run.status == "completed", result.run.error
    timeline = result.run.model_timeline
    assert timeline is not None and len(timeline) == 2
    switch_iteration = timeline[1]["from_iteration"]

    records = [c for c in (result.run.compactions or []) if c.get("trigger") == "model_switch"]
    assert len(records) == 1
    assert records[0]["kind"] == "elision"

    # `provider.calls` is 0-indexed; the new segment's first call carried the
    # forced pass's compacted wire.
    first_new_call = provider.calls[switch_iteration - 1]
    by_call_id = {
        m.tool_call_id: m for m in first_new_call.messages if m.role == "tool"
    }
    # `call-{iteration}-1`: ReplayProvider's own id scheme, one tool call per
    # scripted turn (see `ReplayProvider.stream`).
    assert "elided by tret" not in (by_call_id["call-5-1"].content or "")
    assert "elided by tret" in (by_call_id["call-1-1"].content or "")


# ── (g) the per-iteration budget line ──────────────────────────────────────────
# The model is told where it stands against every cap the engine already
# enforces — iteration, spend, context, and (when the harness sets one) the
# output-token budget — as a line appended to the wire only. `harness_module`
# is already imported above; its own private helpers are reused here rather
# than re-implementing the k/M rounding, so these tests fail on a real
# regression in what the engine sends and not on this file's own copy of the
# formatting drifting out of sync with it.
BUDGET_LINE_RE = re.compile(
    r"\[tret budget: iteration (?P<iteration>\d+) of (?P<max_iterations>\d+)"
    r" · \$(?P<cost>\d+\.\d{2}) of \$(?P<max_cost>\d+\.\d{2}) spent"
    r"(?: · ~(?P<est_tokens>[\d.]+[kM]?) of (?P<context_limit>[\d.]+[kM]?) context tokens)?"
    r"(?: · output (?P<output_so_far>[\d.]+[kM]?) of (?P<output_budget>[\d.]+[kM]?))?\]"
)


def _parse_token_budget(s: str) -> float:
    """The inverse of `harness_module._format_token_budget`: `"795.9k"` ->
    `795900.0`, `"2.1M"` -> `2_100_000.0`, `"512"` -> `512.0`. Lets a test
    compare the budget line's rounded figure back against an exact expected
    token count without re-deriving the same rounding rule by hand.
    """
    if s.endswith("M"):
        return float(s[:-1]) * 1_000_000
    if s.endswith("k"):
        return float(s[:-1]) * 1_000
    return float(s)


async def _set_loop_config(world, harness_id, **overrides) -> None:
    """Test-only: `world.create_harness` exposes only the loop_config keys
    golden runs commonly need, so a scenario after a key of its own (here,
    `budget_line`) reaches into the row directly rather than growing that
    helper's signature for one flag no other suite needs.
    """
    async with world.session_factory() as db:
        harness = await db.get(Harness, harness_id)
        harness.loop_config = {**(harness.loop_config or {}), **overrides}
        await db.commit()


async def test_budget_line_appears_on_the_wire_with_the_runs_own_numbers(world):
    """Every call the model sees ends with a budget line whose iteration,
    spend-so-far, context-window and output-tokens-so-far all agree with the
    run's own state at that point — never the transcript, which this test
    proves byte-identical to the same script run with the feature off by
    actually running both and diffing `run.messages`.
    """
    harness_id = await world.create_harness(
        name="Budget Line Analyst", max_iterations=6, max_run_output_tokens=2000
    )
    provider = ReplayProvider(divergence_happy_script())
    result = await world.run(
        provider=provider,
        harness_id=harness_id,
        task_type="divergence_assessment",
        task_input={"site_id": SITE, "peril": PERIL},
    )
    assert result.run.status == "completed", result.run.error

    usage_events = result.events_of("usage")
    assert len(usage_events) == len(provider.calls) == 5

    # `create_harness` always pins `loop_config.max_output_tokens` to 4096 and
    # (with no `model_policy=` of its own) `adaptive.context_headroom` to
    # `STATIC_ADAPTIVE`'s — which, like `DEFAULT_ADAPTIVE`, leaves headroom at
    # its own default — so the context limit the engine is enforcing here is
    # exactly `context_budget(GOLDEN_MODEL's window, 4096, DEFAULT_CONTEXT_HEADROOM)`,
    # not just "some positive number".
    model_info = ModelCatalog().get(GOLDEN_MODEL)
    expected_context_limit = harness_module.context_budget(
        model_info.context_window, 4096, DEFAULT_CONTEXT_HEADROOM
    )
    expected_context_limit_str = harness_module._format_token_budget(expected_context_limit)
    # This run never hits `context_pressure` — every clause below is read off
    # a run that stayed comfortably inside its own window the whole way.
    assert result.events_of("context_pressure") == []

    cost_so_far = Decimal("0")
    output_so_far = 0
    for i, call in enumerate(provider.calls):
        last = call.last_message
        assert last is not None and last.content
        m = BUDGET_LINE_RE.search(last.content)
        assert m, f"no budget line on call {i}: {last.content!r}"
        assert last.content.rstrip().endswith("]"), "the line must end the message"

        assert int(m["iteration"]) == i + 1
        assert int(m["max_iterations"]) == 6
        # Cost and output tokens are what prior turns booked — never this
        # turn's own, which has not happened yet.
        assert m["cost"] == f"{cost_so_far:.2f}"
        assert m["output_so_far"] == harness_module._format_token_budget(output_so_far)
        assert m["output_budget"] == harness_module._format_token_budget(2000)

        # The context clause: the limit is constant for the run (one model,
        # no switch), and the estimate is a positive number that never
        # exceeds it — consistent with `context_pressure` never having fired.
        assert m["context_limit"] == expected_context_limit_str
        assert 0 < _parse_token_budget(m["est_tokens"]) <= expected_context_limit

        cost_so_far = Decimal(str(usage_events[i].data["cost_usd"]))
        output_so_far = usage_events[i].data["output_tokens"]

    # Wire-only: the persisted transcript carries none of it.
    for msg in result.run.messages:
        assert "[tret budget:" not in (msg.get("content") or "")

    # And the same script, run with the feature off, produces the identical
    # persisted transcript — the wire-only guarantee, proven rather than
    # inferred from the absence check above.
    off_harness_id = await world.create_harness(
        name="Budget Line Analyst (off)", max_iterations=6, max_run_output_tokens=2000
    )
    await _set_loop_config(world, off_harness_id, budget_line=False)
    twin = await world.run(
        provider=ReplayProvider(divergence_happy_script()),
        harness_id=off_harness_id,
        task_type="divergence_assessment",
        task_input={"site_id": SITE, "peril": PERIL},
    )
    assert twin.run.status == "completed", twin.run.error
    # Findings get a freshly generated id each run — the one thing genuinely
    # non-deterministic between two identical scripts — so it is scrubbed
    # before the comparison; nothing budget-line-related touches it.
    uuid_re = re.compile(
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I
    )

    def _scrub(messages: list[dict]) -> list[dict]:
        return [
            {**m, "content": uuid_re.sub("<uuid>", m["content"]) if m.get("content") else m["content"]}
            for m in messages
        ]

    assert _scrub(result.run.messages) == _scrub(twin.run.messages)


async def test_budget_line_off_by_loop_config(world):
    """`loop_config.budget_line: false` opts a harness out entirely."""
    harness_id = await world.create_harness(name="No Budget Line", max_iterations=6)
    await _set_loop_config(world, harness_id, budget_line=False)
    provider = ReplayProvider(divergence_happy_script())
    result = await world.run(
        provider=provider,
        harness_id=harness_id,
        task_type="divergence_assessment",
        task_input={"site_id": SITE, "peril": PERIL},
    )
    assert result.run.status == "completed", result.run.error
    assert provider.calls, "the script should have run"
    for call in provider.calls:
        last = call.last_message
        assert last is not None
        assert "[tret budget:" not in (last.content or "")
    for msg in result.run.messages:
        assert "[tret budget:" not in (msg.get("content") or "")


async def test_budget_line_coexists_with_a_compaction_elision_marker(world):
    """The line sits on the final message; elision markers sit on whichever
    earlier messages compaction replaced. A forced-low context budget (same
    technique as `tests/evals/test_context_pressure.py`) makes elision certain
    without engineering a real million-token transcript.
    """
    documents = [
        await world.create_document(
            filename=f"report-{i}.txt",
            text=f"REPORT {i}\n" + ("The site assessment narrative continues. " * 400),
        )
        for i in range(3)
    ]
    harness_id = await world.create_harness(
        name="Budget Line Under Pressure",
        tool_names=[
            "read_document",
            "lookup_dataset",
            "record_verdict",
            "file_data_request",
        ],
        max_iterations=10,
        # `create_harness`'s own default pins `adaptive` to `STATIC_ADAPTIVE`
        # (compaction "off" included) for reproducibility — exactly wrong for
        # a scenario whose whole point is forcing compaction, so this stays
        # pinned to one model (routing is not what is under test here) but
        # asks for `compaction: "auto"` explicitly, same as `create_harness`'s
        # own docstring says to for a scenario that needs the engine's real
        # adaptive behavior.
        model_policy={
            "mode": "pinned",
            "model": GOLDEN_MODEL,
            "adaptive": {"compaction": "auto"},
        },
    )
    provider = ReplayProvider(
        [
            *[
                ScriptedTurn(
                    text=f"Reading report {i}.",
                    tool_calls=[ScriptedCall("read_document", {"document_id": str(d)})],
                )
                for i, d in enumerate(documents)
            ],
            *divergence_happy_script(),
        ]
    )
    with patch("tret.engine.harness.context_budget", return_value=3_000):
        result = await world.run(
            provider=provider,
            harness_id=harness_id,
            task_type="divergence_assessment",
            task_input={"site_id": SITE, "peril": PERIL},
            document_ids=documents,
        )

    assert result.run.status == "completed", result.run.error
    assert any(e.data.get("kind") == "elision" for e in result.events_of("compaction"))

    last_call = provider.calls[-1]
    m = BUDGET_LINE_RE.search(last_call.last_message.content or "")
    assert m
    # This harness never sets `max_run_output_tokens`, so the output clause
    # is omitted entirely rather than shown against some other cap.
    assert m["output_so_far"] is None and m["output_budget"] is None
    # At least one earlier message on the same wire was elided...
    assert any(
        "elided by tret" in (m.content or "") for m in last_call.messages[:-1]
    )
    # ...and the marker never lands on the message the budget line is on.
    assert "elided by tret" not in last_call.last_message.content


# ── exact token counting near the boundary ──────────────────────────────────
# Anthropic's newest tokenizer runs roughly 30% ahead of chars/4 on the same
# text, so right at the edge of a window — exactly where a compaction decision
# gets made — the chars/4 estimate can say "fits" when the real prompt does
# not. `Provider.count_tokens` (`tret/providers/base.py`) is the fix; these
# scenarios drive it through the real engine loop rather than unit-testing
# `EXACT_COUNT_THRESHOLD` in isolation, because what matters is the decision
# it feeds — `over_budget`, the compaction record, the `context_pressure`
# event — not the comparison by itself.
_EXACT_COUNT_BULK = "The site assessment narrative continues. " * 900


class CountingProvider(ReplayProvider):
    """A `ReplayProvider` whose `count_tokens` is scripted rather than left at
    the base class's default `None` (see `Provider.count_tokens`).

    `counts` is a queue: each call to `count_tokens` consumes the next entry,
    or answers `None` once the queue is empty — the same "provider ran out of
    scripted answers" fallback a real provider's silence would produce, not a
    script violation, since one aim of these scenarios is a provider that never
    gives a second answer.

    Every call also records how many `stream()` calls have happened so far
    (`self.count_call_iterations`), which is exactly the (0-based) iteration
    it was asked for — `engine/harness.py` always resolves `count_tokens`
    before that same iteration's own `stream()` call, never after.
    """

    def __init__(self, turns, *, counts, **kwargs):
        super().__init__(turns, **kwargs)
        self._counts = list(counts)
        self.count_call_iterations: list[int] = []

    async def count_tokens(self, *, model, system, messages, tools):
        self.count_call_iterations.append(len(self.calls))
        if not self._counts:
            return None
        return self._counts.pop(0)


def _read_report(document_id) -> ScriptedCall:
    return ScriptedCall("read_document", {"document_id": str(document_id)})


async def _exact_count_run(world, *, limit: int, counts: list[int]):
    """Four bulk `read_document` calls, then the real divergence script.

    Same shape as `tests/evals/test_context_pressure.py`'s own long run — the
    chars/4 growth it produces (roughly 3.4k, 8.4k, 13.5k, 18.5k, 23.6k tokens
    across the first five iterations, budget line included, measured directly
    off this exact script) is what `limit` is tuned against in the tests
    below, not a coincidence of this helper's shape.
    """
    documents = [
        await world.create_document(filename=f"report-{i}.txt", text=f"REPORT {i}\n{_EXACT_COUNT_BULK}")
        for i in range(4)
    ]
    harness_id = await world.create_harness(
        name="Exact Count Analyst",
        tool_names=[
            "read_document",
            "search_documents",
            "lookup_dataset",
            "record_verdict",
            "file_data_request",
        ],
        max_iterations=16,
    )
    provider = CountingProvider(
        [
            *[
                ScriptedTurn(text=f"Reading report {i}.", tool_calls=[_read_report(d)])
                for i, d in enumerate(documents)
            ],
            *divergence_happy_script(),
        ],
        counts=counts,
    )
    with patch("tret.engine.harness.context_budget", return_value=limit):
        result = await world.run(
            provider=provider,
            harness_id=harness_id,
            task_type="divergence_assessment",
            task_input={"site_id": SITE, "peril": PERIL},
            document_ids=documents,
        )
    return result, provider


async def test_below_threshold_the_provider_is_never_asked(world):
    """The first four iterations' chars/4 estimate (~3.4k-18.5k) stays under
    85% of a 23.6k limit, so `count_tokens` stays silent until the fifth."""
    result, provider = await _exact_count_run(world, limit=23_600, counts=[30_000])
    assert result.run.status == "completed", result.run.error
    assert provider.count_call_iterations == [4]


async def test_an_exact_count_over_budget_compacts_even_though_chars4_read_under(world):
    """The chars/4 estimate at iteration 5 (~23.6k) is under the 23.6k limit —
    this run would not compact at all on chars/4 alone (see the sibling
    `..._never_asked` test's own limit, which is exactly this number). The
    scripted exact count (30k) is over it, and that is what must win: the
    `context_pressure` event and the compaction record it causes both have to
    show the real, larger figure and say where it came from.
    """
    result, provider = await _exact_count_run(world, limit=23_600, counts=[30_000])
    assert result.run.status == "completed", result.run.error

    pressure = result.events_of("context_pressure")
    assert pressure, "the exact count must have pushed this iteration over budget"
    fifth = next(e for e in pressure if e.data["iteration"] == 5)
    assert fifth.data["est_input_tokens"] == 30_000
    assert fifth.data["basis"] == "provider_count"

    triggered = [c for c in result.run.compactions if c["iteration"] == 5]
    assert triggered, "iteration 5 must have run a compaction pass"
    assert triggered[0]["basis"] == "provider_count"
    assert triggered[0]["before_est_tokens"] == 30_000


async def test_a_provider_that_cannot_count_is_not_asked_again_this_run(world):
    """A 3.9k limit crosses the exact-count threshold as early as iteration 1
    (chars/4 ~3.4k there) and stays well past it every iteration after — a
    provider asked on every one of those would show up here many times over.
    Scripted with an empty `counts` queue, so every call answers `None`, the
    same as the base `Provider.count_tokens` a real unsupported provider
    never overrides at all.
    """
    result, provider = await _exact_count_run(world, limit=3_900, counts=[])
    assert result.run.status == "completed", result.run.error
    assert provider.count_call_iterations == [0]
    assert any(e.data.get("basis") == "chars4" for e in result.events_of("context_pressure"))


# ── grounding: a chat/freeform reply's numbers must trace to this run ─────────
def _grounding_nudges(result) -> list[dict]:
    return [
        m
        for m in result.run.messages
        if (m.get("meta") or {}).get(ENGINE_NUDGE_KEY) == NUDGE_GROUNDING
    ]


async def test_a_fabricated_figure_gets_one_grounding_nudge_then_completes(world):
    """The motivating scenario: a `lookup_dataset` call that comes back with no
    rows, followed by a reply that states a score and a vintage anyway. One
    nudge, a clean rewrite, and `run.grounding` records exactly what happened.
    """
    provider = ReplayProvider(
        [
            ScriptedTurn(
                text="Looking up the hazard score.",
                tool_calls=[_lookup("hazard_scores", site_id=GAP_SITE, peril=PERIL)],
            ),
            ScriptedTurn(
                text=(
                    "the retrieved record shows score 58, rating moderate, source "
                    "GlobalFloodModel v4, vintage 2021"
                )
            ),
            ScriptedTurn(text="I could not find a hazard score for this site in this run."),
        ]
    )
    harness_id = await world.create_harness(tool_names=["lookup_dataset"])
    result = await world.run(
        provider=provider,
        harness_id=harness_id,
        task_type="freeform",
        task_input={"message": f"What is the flood hazard score for site {GAP_SITE}?"},
    )

    assert result.run.status == "completed", result.run.error
    nudges = _grounding_nudges(result)
    assert len(nudges) == 1
    assert nudges[0]["meta"]["unsupported"] == ["58", "2021"]
    assert _legacy_grounding(result.run.grounding) == {
        "checked": True,
        "status": "repaired",
        "attempts": 1,
        "unsupported": [],
        "first_unsupported": ["58", "2021"],
    }


async def test_a_reply_that_repeats_a_lookups_own_no_match_filter_is_still_flagged(world):
    """`lookup_dataset`'s own "No rows ... match {filters}" message echoes the
    filters it was called with verbatim — including any number the model
    happened to pass as a filter value. That echo must not launder a
    fabricated figure into evidence just because the model asked for it by
    that exact number: the reply below cites "58" only because it put "58"
    into its own `filters`, not because anything was actually retrieved.
    """
    provider = ReplayProvider(
        [
            ScriptedTurn(
                text="Looking up the hazard score.",
                tool_calls=[_lookup("hazard_scores", site_id=GAP_SITE, peril=PERIL, score=58)],
            ),
            ScriptedTurn(text="the retrieved record shows score 58"),
            ScriptedTurn(text="I could not find a hazard score for this site in this run."),
        ]
    )
    harness_id = await world.create_harness(tool_names=["lookup_dataset"])
    result = await world.run(
        provider=provider,
        harness_id=harness_id,
        task_type="freeform",
        task_input={"message": f"What is the flood hazard score for site {GAP_SITE}?"},
    )

    assert result.run.status == "completed", result.run.error
    nudges = _grounding_nudges(result)
    assert len(nudges) == 1
    assert nudges[0]["meta"]["unsupported"] == ["58"]


async def test_a_reply_that_only_cites_retrieved_and_user_numbers_is_never_nudged(world):
    """S-003's real flood score (22, vintage 2018) plus a number from the
    user's own message — nothing here was never retrieved or said."""
    provider = ReplayProvider(
        [
            ScriptedTurn(
                text="Looking up the hazard score.",
                tool_calls=[_lookup("hazard_scores", site_id=SITE, peril=PERIL)],
            ),
            ScriptedTurn(
                text=(
                    "The retrieved score is 22 (rating low, vintage 2018), well under your "
                    "stated threshold of 500."
                )
            ),
        ]
    )
    harness_id = await world.create_harness(tool_names=["lookup_dataset"])
    result = await world.run(
        provider=provider,
        harness_id=harness_id,
        task_type="freeform",
        task_input={
            "message": f"What's the flood score for site {SITE}? My threshold is 500."
        },
    )

    assert result.run.status == "completed", result.run.error
    assert _grounding_nudges(result) == []
    assert _legacy_grounding(result.run.grounding) == {
        "checked": True,
        "status": "clean",
        "attempts": 0,
        "unsupported": [],
        "first_unsupported": [],
    }


async def test_numbers_from_conversation_history_are_accepted_as_evidence(world):
    """`task_input["_history"]`'s user-role entries — an earlier turn's own
    words — are evidence even when nothing in *this* run's tools or system
    prompt repeats them. A `lookup_dataset` call is scripted purely so the
    check runs at all (otherwise, with no tool ever called and nothing
    retrieved, this run would be `skipped` rather than exercise the history
    evidence path this test is actually about — see
    `test_a_pure_knowledge_reply_is_never_checked_no_retrieval_to_contradict`
    for that case).
    """
    provider = ReplayProvider(
        [
            ScriptedTurn(
                text="Checking the current hazard score.",
                tool_calls=[_lookup("hazard_scores", site_id=SITE, peril=PERIL)],
            ),
            ScriptedTurn(text="Your threshold of 777 still stands; nothing else to add."),
        ]
    )
    harness_id = await world.create_harness(tool_names=["lookup_dataset"])
    result = await world.run(
        provider=provider,
        harness_id=harness_id,
        task_type="freeform",
        task_input={
            "message": "Any update?",
            "_history": [
                {"role": "user", "content": "set my threshold to 777"},
                {"role": "assistant", "content": "understood, 777 it is"},
            ],
        },
    )

    assert result.run.status == "completed", result.run.error
    assert _grounding_nudges(result) == []
    assert result.run.grounding["status"] == "clean"


async def test_a_repeated_fabricated_figure_is_never_self_evidence(world):
    """The fix this locks in: an earlier turn of *this run* is never evidence,
    not even for the model's own next attempt. A reply that fails the
    grounding check, gets nudged, and then simply repeats the same fabricated
    number does not get to "cite" its own rejected draft — it fails again.

    Three replies, all "58", after a lookup that comes back with no rows: two
    nudges (the model gets two rewrites), then shipped unresolved rather than
    asked for a third.
    """
    provider = ReplayProvider(
        [
            ScriptedTurn(
                text="Looking up the hazard score.",
                tool_calls=[_lookup("hazard_scores", site_id=GAP_SITE, peril=PERIL)],
            ),
            ScriptedTurn(text="the retrieved record shows score 58"),
            ScriptedTurn(text="to confirm, the score is 58"),
            ScriptedTurn(text="the score remains 58"),
        ]
    )
    harness_id = await world.create_harness(tool_names=["lookup_dataset"])
    result = await world.run(
        provider=provider,
        harness_id=harness_id,
        task_type="freeform",
        task_input={"message": f"What is the flood hazard score for site {GAP_SITE}?"},
    )

    assert result.run.status == "completed", result.run.error
    nudges = _grounding_nudges(result)
    assert len(nudges) == 2
    assert all(m["meta"][ENGINE_NUDGE_KEY] == "grounding" for m in nudges)
    assert _legacy_grounding(result.run.grounding) == {
        "checked": True,
        "status": "unresolved",
        "attempts": 3,
        "unsupported": ["58"],
        "first_unsupported": ["58"],
    }


async def test_three_grounding_failures_in_a_row_exhaust_the_repair_budget(world):
    """`GROUNDING_MAX_REPAIRS = 3`: the model gets two rewrites (a nudge after
    the first failure, a nudge after the second); the third failing reply is
    kept as-is (never blanked) and flagged unresolved rather than asked for a
    third rewrite.
    """
    provider = ReplayProvider(
        [
            ScriptedTurn(
                text="Looking up the hazard score.",
                tool_calls=[_lookup("hazard_scores", site_id=GAP_SITE, peril=PERIL)],
            ),
            ScriptedTurn(text="the retrieved record shows score 58, vintage 2021"),
            ScriptedTurn(text="apologies — the correct figures are score 77, vintage 1999"),
            ScriptedTurn(text="final answer: score 33, vintage 2010"),
        ]
    )
    harness_id = await world.create_harness(tool_names=["lookup_dataset"])
    result = await world.run(
        provider=provider,
        harness_id=harness_id,
        task_type="freeform",
        task_input={"message": f"What is the flood hazard score for site {GAP_SITE}?"},
    )

    assert result.run.status == "completed", result.run.error
    nudges = _grounding_nudges(result)
    assert len(nudges) == 2  # the 3rd failure exhausts the budget, kept rather than retried
    assert _legacy_grounding(result.run.grounding) == {
        "checked": True,
        "status": "unresolved",
        "attempts": 3,
        "unsupported": ["33", "2010"],
        "first_unsupported": ["58", "2021"],
    }
    last = result.run.messages[-1]
    assert last["role"] == "assistant"
    assert last["content"] == "final answer: score 33, vintage 2010"


async def test_a_grounding_failure_on_the_last_iteration_is_not_nudged(world):
    """The last iteration is never spent on a nudge that cannot be acted on —
    there is no further turn left for the rewrite it would ask for. Here the
    ceiling is 2: iteration 1 is the tool call, iteration 2 is the bad reply,
    which IS the run's last iteration. Rather than append a nudge nothing can
    answer and let the ceiling end the run `failed`, the harness ships the
    reply as-is, flags it `unresolved`, and lets `_final_status` complete the
    run normally — exactly as it would for a run with iterations to spare
    that simply exhausted its own repair budget.
    """
    harness_id = await world.create_harness(tool_names=["lookup_dataset"], max_iterations=2)
    provider = ReplayProvider(
        [
            ScriptedTurn(
                text="Looking up the hazard score.",
                tool_calls=[_lookup("hazard_scores", site_id=GAP_SITE, peril=PERIL)],
            ),
            ScriptedTurn(text="the retrieved record shows score 58"),
        ]
    )
    result = await world.run(
        provider=provider,
        harness_id=harness_id,
        task_type="freeform",
        task_input={"message": f"What is the flood hazard score for site {GAP_SITE}?"},
    )

    assert result.run.status == "completed", result.run.error
    assert result.run.error is None
    assert _legacy_grounding(result.run.grounding) == {
        "checked": True,
        "status": "unresolved",
        "attempts": 1,
        "unsupported": ["58"],
        "first_unsupported": ["58"],
    }
    assert _grounding_nudges(result) == []


async def test_a_pure_knowledge_reply_is_never_checked_no_retrieval_to_contradict(world):
    """No tool ran this run and nothing was retrieved — there is nothing a
    reply's numbers could contradict, so the check does not run at all rather
    than pattern-matching a knowledge answer against an empty evidence set.
    `run.grounding` records `checked: False, status: "skipped"` so an
    operator (and the chat UI) can tell "not checked" apart from "checked and
    found nothing wrong".
    """
    provider = ReplayProvider(
        [ScriptedTurn(text="Flood models often cite a 100-year return period as a baseline.")]
    )
    harness_id = await world.create_harness(tool_names=["lookup_dataset"])
    result = await world.run(
        provider=provider,
        harness_id=harness_id,
        task_type="freeform",
        task_input={"message": "In general terms, how are flood return periods described?"},
    )

    assert result.run.status == "completed", result.run.error
    assert _grounding_nudges(result) == []
    assert _legacy_grounding(result.run.grounding) == {
        "checked": False,
        "status": "skipped",
        "attempts": 0,
        "unsupported": [],
        "first_unsupported": [],
    }


async def test_grounding_is_not_written_over_an_empty_final_reply(world):
    """The empty-reply guard owns an empty final turn's status, not the
    grounding check: a fabricated reply gets nudged once, then two empty
    replies in a row end the run `completed_without_output` — and
    `run.grounding` is left exactly as it was before those empty turns (never
    set, since the nudged turn never got to finish), not overwritten with a
    spurious "clean" verdict over a reply that said nothing at all.
    """
    provider = ReplayProvider(
        [
            ScriptedTurn(
                text="Looking up the hazard score.",
                tool_calls=[_lookup("hazard_scores", site_id=GAP_SITE, peril=PERIL)],
            ),
            ScriptedTurn(text="the retrieved record shows score 58"),
            ScriptedTurn(text=""),
            ScriptedTurn(text=""),
        ]
    )
    harness_id = await world.create_harness(tool_names=["lookup_dataset"])
    result = await world.run(
        provider=provider,
        harness_id=harness_id,
        task_type="freeform",
        task_input={"message": f"What is the flood hazard score for site {GAP_SITE}?"},
    )

    assert result.run.status == "completed_without_output", result.run.error
    assert result.run.grounding is None
    assert len(_grounding_nudges(result)) == 1


async def test_a_verdict_task_never_checks_grounding(world):
    """A divergence_assessment run has a terminal tool — its numbers are
    already held to the cited-values cross-check, and `run.grounding` stays
    null rather than double-checking the same prose a second way.
    """
    result = await run_happy_path(world)

    assert result.run.status == "completed", result.run.error
    assert result.run.grounding is None
    assert _grounding_nudges(result) == []


# ── chat/freeform reaches the workspace's documents with none attached ────────
# `search_documents`/`read_document` used to see only `run.document_ids`, and a
# chat run always has none — so a chat user asking about a document already
# sitting in their project always got "No documents are attached to this run".
# A chat/freeform run with nothing explicitly attached now searches (and may
# read) every document of its own project instead; a specialist task with
# nothing attached keeps the old, narrower refusal.
PLANTED_SENTENCE = (
    "The riverside warehouse floods every leap year according to the site engineer."
)


async def test_a_chat_run_with_no_documents_searches_every_document_in_the_project(world):
    document_id = await world.create_document(
        filename="site-notes.md",
        text=f"# Site Notes\n\n{PLANTED_SENTENCE} The rest of this memo is routine "
        "maintenance chatter with no bearing on flood risk.",
    )
    harness_id = await world.create_harness(tool_names=["search_documents", "read_document"])
    provider = ReplayProvider(
        [
            ScriptedTurn(
                text="Searching the project's documents for flood mentions.",
                tool_calls=[ScriptedCall("search_documents", {"query": "riverside warehouse floods"})],
            ),
            ScriptedTurn(text="Found it: the riverside warehouse floods every leap year."),
        ]
    )
    result = await world.run(
        provider=provider,
        harness_id=harness_id,
        task_type="chat",
        task_input={"message": "Does anything in our documents mention flooding?"},
    )

    assert result.run.status == "completed", result.run.error
    assert result.tool_errors == []
    hits = result.tool_results("search_documents")
    assert len(hits) == 1
    assert PLANTED_SENTENCE in hits[0]["result"]
    assert str(document_id) in hits[0]["result"]


async def test_a_specialist_run_with_no_documents_still_refuses_to_search(world):
    """The widened scope is for chat/freeform only — `evidence_extraction`
    (a declared, non-generic task type) with nothing attached must still get
    the plain "no documents" refusal, never a fallback to the whole project.
    """
    harness_id = await world.create_harness(
        tool_names=["search_documents", "read_document", "record_finding", "file_data_request"]
    )
    provider = ReplayProvider(
        [
            ScriptedTurn(
                text="Looking for evidence documents first.",
                tool_calls=[ScriptedCall("search_documents", {"query": "governance"})],
            ),
            ScriptedTurn(text="No documents were attached to this run; nothing to extract."),
            ScriptedTurn(text="Confirming there is nothing further to record."),
        ]
    )
    result = await world.run(
        provider=provider,
        harness_id=harness_id,
        task_type="evidence_extraction",
        task_input={"focus": "governance evidence"},
    )

    assert result.tool_errors == [
        {
            "tool": "search_documents",
            "id": "call-1-1",
            "error": True,
            "result": "Tool error: No documents are attached to this run",
        }
    ]
    assert result.run.status == "completed_without_output", result.run.error


async def test_another_projects_document_is_never_returned_by_a_project_wide_search(world):
    """The project-wide fallback is scoped by `project_id`, not left to trust
    whatever ids happen to exist — a document belonging to a different
    project must never surface in this project's chat search, and reading it
    directly by id must still be refused.
    """
    await world.create_document(filename="site-notes.md", text=f"# Site Notes\n\n{PLANTED_SENTENCE}")
    async with world.session_factory() as db:
        other_project = Project(workspace_id=world.workspace_id, name="Other Project")
        db.add(other_project)
        await db.flush()
        foreign_doc = Document(
            project_id=other_project.id,
            filename="other-site-notes.md",
            content_type="text/markdown",
            byte_size=100,
            storage_path="golden://other-site-notes.md",
            extracted_text=(
                "# Other Site\n\nThe downtown annex has a brand new sprinkler system "
                "installed last spring, unrelated to any flood risk."
            ),
            extraction_status="completed",
            meta={},
            sha256="0" * 64,
            uploaded_by=world.user_id,
        )
        db.add(foreign_doc)
        await db.commit()
        foreign_doc_id = foreign_doc.id

    harness_id = await world.create_harness(tool_names=["search_documents", "read_document"])
    provider = ReplayProvider(
        [
            ScriptedTurn(
                text="Searching the project's documents.",
                tool_calls=[ScriptedCall("search_documents", {"query": "sprinkler downtown annex"})],
            ),
            ScriptedTurn(
                text="Trying to read the other project's document directly.",
                tool_calls=[ScriptedCall("read_document", {"document_id": str(foreign_doc_id)})],
            ),
            ScriptedTurn(text="That document is not part of this project; nothing else to report."),
        ]
    )
    result = await world.run(
        provider=provider,
        harness_id=harness_id,
        task_type="chat",
        task_input={"message": "Any mention of sprinklers in our documents?"},
    )

    search_hits = result.tool_results("search_documents")
    assert len(search_hits) == 1
    # The other project's document is the only one that would ever match this
    # query — an empty result proves the search never reached across projects,
    # not just that this particular query happened to rank it low.
    assert search_hits[0]["result"] == "No matches for 'sprinkler downtown annex' in this project's documents."
    assert str(foreign_doc_id) not in search_hits[0]["result"]

    read_calls = result.tool_results("read_document")
    assert len(read_calls) == 1
    assert read_calls[0]["error"] is True
    assert "not found in this project" in read_calls[0]["result"].lower()
    assert result.run.status == "completed", result.run.error
