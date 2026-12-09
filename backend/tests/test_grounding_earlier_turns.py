"""The number check counts tool results of EARLIER turns of the same conversation.

A figure read from a source in turn 1 is still a sourced figure in turn 2. The
rules are the in-run ones (`grounding.evidence_numbers`); the loader
(`engine/earlier_evidence.py`) only decides which stored results are handed over
and which reads of Tret's own files are excluded today.
"""
from __future__ import annotations

import logging
import types
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from tests import test_learning_files as base
from tests.evals.replay_provider import ReplayProvider, ScriptedCall, ScriptedTurn
from tests.test_cohort_sources import _accept, _doc, _saved
from tests.test_learning_run_loop import world  # noqa: F401  (fixture)
from tret.api import accepted_files
from tret.db.models import Conversation, Document, Run
from tret.engine import harness as harness_module
from tret.engine.calculator import evaluate
from tret.engine.earlier_evidence import (
    MAX_EARLIER_TURNS,
    MAX_RESULT_CHARS,
    load_earlier_results,
)
from tret.engine.grounding import (
    DELEGATION_TOOLS,
    DOCUMENT_META_KEY,
    GENERATED_MARKER,
    REREAD_TOOLS,
    EarlierResult,
    EarlierResults,
    evidence_numbers,
    grounding_nudge_message,
    unsupported_numbers,
)
from tret.providers.base import Msg, ToolCall

env = base.env  # disposable sqlite tret (cohort workspace, one project, one run)

DOC_ID = str(uuid.uuid4())


def _read(content, *, excluded=False, name="read_document", arguments=None):
    return EarlierResult(
        name=name, content=content, arguments=arguments if arguments is not None else {"document_id": DOC_ID},
        excluded=excluded,
    )


def _ev(*earlier, messages=None, task_input=None, system=""):
    return evidence_numbers(
        system=system, messages=messages or [], task_input=task_input or {}, earlier_results=list(earlier)
    )


# ── the rules (pure) ─────────────────────────────────────────────────────────
def test_a_figure_read_in_an_earlier_turn_is_supported_now():
    reply = "Scope 2 was 48,213 tCO2e."
    assert unsupported_numbers(reply, _ev()) == ["48,213"]
    assert unsupported_numbers(reply, _ev(_read("# report\nScope 2 total 48213 tCO2e"))) == []


def test_a_figure_only_an_earlier_assistant_message_stated_is_still_flagged():
    history = [{"role": "assistant", "content": "Scope 2 was 48,213 tCO2e.", "tool_calls": [], "meta": {}}]
    ev = _ev(_read("# report\nScope 1 total 120 tCO2e"), task_input={"_history": history})
    assert unsupported_numbers("Scope 2 was 48,213 tCO2e.", ev) == ["48,213"]
    assert unsupported_numbers("Scope 1 was 120 tCO2e.", ev) == []


def test_an_earlier_read_of_a_file_tret_wrote_stays_excluded():
    ev = _ev(_read(f"{GENERATED_MARKER}\n# draft\nScope 2 total 48213", excluded=True))
    assert "48213" not in ev


def test_the_loader_decides_exclusion_not_the_marker_text():
    # not excluded by the loader (accepted since): the marker line itself carries no figure
    ev = _ev(_read(f"{GENERATED_MARKER}\n# draft\nScope 2 total 48213", excluded=False))
    assert "48213" in ev


def test_numbers_the_earlier_call_echoed_back_are_not_evidence():
    result = EarlierResult(
        name="lookup_dataset",
        content='No rows in \'hazard_scores\' match {"score": 58}',
        arguments={"dataset": "hazard_scores", "filters": {"score": 58}},
    )
    assert "58" not in _ev(result)


def test_measured_figures_from_earlier_turns_back_only_measurement_claims():
    measured = EarlierResult(
        name="measure_file",
        content="Tret measured: 4,120 characters",
        arguments={"document_id": DOC_ID},
        meta={"measured": ["4,120"]},
    )
    ev = _ev(measured)
    assert "4120" in ev.measured and "4120" not in ev
    assert unsupported_numbers("The file is 4,120 characters long.", ev) == []
    assert unsupported_numbers("Emissions were 4,120 tonnes.", ev) == ["4,120"]


def test_a_calculate_total_built_from_earlier_turn_evidence_is_accepted():
    calc = evaluate("1,200 + 850 + 310")
    result = EarlierResult(
        name="calculate",
        content=f"{calc.expression} = {calc.result}",
        meta={"calculated": {"operands": calc.operands, "result": calc.result, "expression": calc.expression}},
    )
    read = _read("Q1 1,200 tonnes; Q2 850 tonnes; Q3 310 tonnes")
    # the operands come from a read of the same earlier turns: the total counts
    assert unsupported_numbers("Total 2,360 tonnes.", _ev(read, result)) == []
    # without the read the operands are unsupported, and so is the total
    assert unsupported_numbers("Total 2,360 tonnes.", _ev(result)) == ["2,360"]
    # a calculate that came BEFORE its operands were read is not re-justified by a later read
    assert unsupported_numbers("Total 2,360 tonnes.", _ev(result, read)) == ["2,360"]


def test_the_calculate_result_of_an_earlier_turn_never_counts_through_its_text():
    result = EarlierResult(name="calculate", content="1 + 2 = 777", meta={"calculated": None})
    assert "777" not in _ev(result)


def test_a_calculate_in_this_run_can_use_earlier_turn_figures():
    calc = evaluate("1,200 + 850")
    msgs = [
        Msg(role="assistant", content="", tool_calls=[ToolCall(id="c1", name="calculate", arguments={"expression": "1,200 + 850"})]),
        Msg(
            role="tool", content="", tool_call_id="c1",
            meta={"calculated": {"operands": calc.operands, "result": calc.result, "expression": calc.expression}},
        ),
    ]
    ev = _ev(_read("Q1 1,200 tonnes; Q2 850 tonnes"), messages=msgs)
    assert unsupported_numbers("Total 2,050 tonnes.", ev) == []
    assert unsupported_numbers("Total 2,050 tonnes.", evidence_numbers(system="", messages=msgs, task_input={})) == ["2,050"]


# ── the nudge ────────────────────────────────────────────────────────────────
def test_the_nudge_lets_the_model_read_an_earlier_source_again_when_it_can():
    text = grounding_nudge_message(["48,213"], can_reread=True)
    assert "read that source again" in text
    assert "`read_document`" in text and "`read_connected_file`" in text
    assert "`offset` and `limit`" in text
    assert "Do not search for new sources" in text
    assert "no source read in this conversation contains" in text and "not available" in text
    assert "do not call a tool again" not in text
    # the measuring and calculate sentences are untouched
    both = grounding_nudge_message(["1"], can_measure_file=True, can_calculate=True, can_reread=True)
    assert "`measure_file`" in both and "`calculate`" in both


def test_the_nudge_keeps_the_old_rule_when_no_read_tool_is_offered():
    assert "do not call a tool again to look for it" in grounding_nudge_message(["48,213"])
    assert set(REREAD_TOOLS) == {"read_document", "read_connected_file"}


# ── the loader ───────────────────────────────────────────────────────────────
NOW = datetime.now(timezone.utc)


def _transcript(*results, reply="Here you go."):
    """A stored run transcript: (tool, arguments, result text[, meta]) tuples, then a reply."""
    out: list[dict] = [{"role": "user", "content": "q", "tool_calls": [], "tool_call_id": None, "meta": {}}]
    for i, item in enumerate(results):
        name, args, content, *rest = item
        cid = f"c{i}"
        out.append({"role": "assistant", "content": "", "tool_calls": [{"id": cid, "name": name, "arguments": args}],
                    "tool_call_id": None, "meta": {}})
        out.append({"role": "tool", "content": content, "tool_calls": [], "tool_call_id": cid, "meta": rest[0] if rest else {}})
    out.append({"role": "assistant", "content": reply, "tool_calls": [], "tool_call_id": None, "meta": {}})
    return out


async def _prior(env, messages, *, age_minutes, conv=None, project=None, parent=None):
    run = Run(
        project_id=(project or env.project).id, harness_id=uuid.uuid4(), task_type="chat",
        conversation_id=(conv or env.conv).id, created_by=env.user.id, status="completed",
        messages=messages, created_at=NOW - timedelta(minutes=age_minutes),
        parent_run_id=parent,
    )
    env.db.add(run)
    await env.db.commit()
    return run


async def _current(env, **kw):
    env.run.created_at = NOW
    await env.db.commit()
    return await load_earlier_results(env.db, env.run, workspace_id=env.ws.id, **kw)


async def test_the_loader_returns_earlier_tool_results_oldest_first_and_nothing_else(env):
    await _prior(env, _transcript(("read_document", {"document_id": DOC_ID}, "Scope 1 120"), reply="Reply with 999."), age_minutes=20)
    await _prior(env, _transcript(("fetch_url", {"url": "u"}, "Page says 7,500 units")), age_minutes=10)
    got = await _current(env)
    assert [(r.name, r.content) for r in got] == [("read_document", "Scope 1 120"), ("fetch_url", "Page says 7,500 units")]
    # a figure only the earlier reply stated is not in the results
    assert not any("999" in r.content for r in got)


async def test_the_loader_never_crosses_conversations_projects_or_the_future(env):
    other = Conversation(project_id=env.project.id, harness_id=uuid.uuid4())
    env.db.add(other)
    await env.db.commit()
    await _prior(env, _transcript(("fetch_url", {}, "other conversation 111")), age_minutes=5, conv=other)
    mine = await _prior(env, _transcript(("fetch_url", {}, "mine 222")), age_minutes=5)
    # a delegated child of the conversation is not a turn of its own
    await _prior(env, _transcript(("fetch_url", {}, "child 333")), age_minutes=4, parent=mine.id)
    # a run created after this one
    await _prior(env, _transcript(("fetch_url", {}, "future 444")), age_minutes=-5)
    assert [r.content for r in await _current(env)] == ["mine 222"]


async def test_a_run_without_a_conversation_gets_nothing_extra(env):
    await _prior(env, _transcript(("fetch_url", {}, "mine 222")), age_minutes=5)
    env.run.conversation_id = None
    env.run.created_at = NOW
    await env.db.commit()
    assert await load_earlier_results(env.db, env.run, workspace_id=env.ws.id) == []


async def test_the_loader_is_bounded_by_turns_and_by_text(env):
    for i in range(MAX_EARLIER_TURNS + 5):
        await _prior(env, _transcript(("fetch_url", {}, f"turn {i}")), age_minutes=100 - i)
    got = await _current(env)
    assert len(got) == MAX_EARLIER_TURNS
    assert got[-1].content == f"turn {MAX_EARLIER_TURNS + 4}"  # newest kept, returned last
    assert got[0].content == "turn 5"  # the five oldest were dropped
    # text budget: newest first until it is spent
    small = await _current(env, max_chars=len("turn 24") * 3)
    assert [r.content for r in small] == ["turn 22", "turn 23", "turn 24"]


async def test_a_read_of_a_generated_file_is_excluded_even_without_the_marker(env):
    gen = _doc(env)
    gen.source_kind = "generated"
    env.db.add(gen)
    await env.db.commit()
    await _prior(env, _transcript(("read_document", {"document_id": str(gen.id)}, "# w1\nScope 2 total 48213")), age_minutes=5)
    [r] = await _current(env)
    assert r.excluded is True
    assert "48213" not in _ev(r)


SHA_V1 = "1" * 64
SHA_V2 = "2" * 64


async def _saved_version(env, sha=SHA_V1):
    """A saved file whose upload recorded the hash of the version Tret wrote."""
    f = await _saved(env)
    f.payload = {**f.payload, "upload": {**f.payload["upload"], "sha256": sha}}
    await env.db.commit()
    return f


def _doc_version(env, sha):
    doc = _doc(env)
    doc.sha256 = sha
    return doc


async def test_a_marked_read_counts_once_the_file_is_accepted_and_stops_if_unaccepted(env):
    f = await _saved_version(env)
    doc = _doc_version(env, SHA_V1)
    env.db.add(doc)
    await env.db.commit()
    marked = f"{GENERATED_MARKER}\n# w1.md\nScope 2 total 48213 tCO2e"
    await _prior(env, _transcript(("read_document", {"document_id": str(doc.id)}, marked)), age_minutes=5)

    [r] = await _current(env)
    assert r.excluded is True and "48213" not in _ev(r)

    await _accept(env, f)
    [r] = await _current(env)
    assert r.excluded is False and "48213" in _ev(r)

    await accepted_files.unaccept_file(f.id, env.user, base_wctx(env), env.db)
    [r] = await _current(env)
    assert r.excluded is True and "48213" not in _ev(r)


async def test_an_unmarked_read_of_a_since_unaccepted_file_is_excluded_now(env):
    f = await _saved(env)
    doc = _doc(env)
    env.db.add(doc)
    await env.db.commit()
    await _accept(env, f)
    await _prior(env, _transcript(("read_document", {"document_id": str(doc.id)}, "# w1.md\nScope 2 total 48213")), age_minutes=5)
    [r] = await _current(env)
    assert r.excluded is False
    await accepted_files.unaccept_file(f.id, env.user, base_wctx(env), env.db)
    [r] = await _current(env)
    assert r.excluded is True


async def test_read_connected_file_is_resolved_through_the_document_id_on_its_meta(env):
    f = await _saved_version(env)
    doc = _doc_version(env, SHA_V1)
    env.db.add(doc)
    await env.db.commit()
    # the banner text names a DIFFERENT document: only the meta decides
    text = (
        f"{GENERATED_MARKER}\n# w1.md (chars 0-30 of 30)\n"
        f"[CONNECTED SOURCE: Site/Docs/tret/w1.md — modified None — document {uuid.uuid4()}]\n\n"
        "Scope 2 total 48213"
    )
    item = ("read_connected_file", {"item_ref": "m365:d:ITEM-1"}, text, {DOCUMENT_META_KEY: str(doc.id)})
    await _prior(env, _transcript(item), age_minutes=5)
    [r] = await _current(env)
    assert r.excluded is True
    await _accept(env, f)
    [r] = await _current(env)
    assert r.excluded is False and "48213" in _ev(r)


async def test_a_read_document_without_meta_falls_back_to_its_call_argument(env):
    doc = _doc_version(env, SHA_V1)
    env.db.add(doc)
    await env.db.commit()
    await _prior(env, _transcript(("read_document", {"document_id": str(doc.id)}, "# w1\nScope 2 total 48213")), age_minutes=5)
    [r] = await _current(env)
    assert r.excluded is True  # the document is Tret's, nobody accepted it: no marker needed
    # a connected read with neither meta nor an argument cannot be resolved: the stored marker decides
    await _prior(env, _transcript(("read_connected_file", {"item_ref": "x"}, f"{GENERATED_MARKER}\nx 5")), age_minutes=4)
    _, unresolved = await _current(env)
    assert unresolved.excluded is True


async def test_an_earlier_read_of_the_accepted_version_counts_an_older_one_does_not(env):
    f = await _saved_version(env, SHA_V2)  # v2 is what was accepted
    old, new = _doc_version(env, SHA_V1), _doc_version(env, SHA_V2)
    env.db.add_all([old, new])
    await env.db.commit()
    marked = f"{GENERATED_MARKER}\n# w1.md\nScope 2 total "
    await _prior(env, _transcript(("read_document", {"document_id": str(old.id)}, marked + "11111")), age_minutes=9)
    await _prior(env, _transcript(("read_document", {"document_id": str(new.id)}, marked + "22222")), age_minutes=8)
    await _accept(env, f)
    older, newer = await _current(env)
    assert older.excluded is True and "11111" not in _ev(older, newer)
    assert newer.excluded is False and "22222" in _ev(older, newer)


async def test_an_acceptance_without_a_version_backs_no_earlier_read(env):
    f = await _saved(env)  # no sha256 on the upload: the acceptance records no version
    doc = _doc_version(env, SHA_V1)
    env.db.add(doc)
    await env.db.commit()
    await _prior(env, _transcript(("read_document", {"document_id": str(doc.id)}, f"{GENERATED_MARKER}\n# w\n48213")), age_minutes=5)
    await _accept(env, f)
    await env.db.refresh(f)
    assert "sha256" not in f.payload["accepted_as_input"]
    [r] = await _current(env)
    assert r.excluded is True


async def test_accepting_records_the_version_that_was_saved(env):
    f = await _saved_version(env, SHA_V2)
    await _accept(env, f)
    await env.db.refresh(f)
    assert f.payload["accepted_as_input"]["sha256"] == SHA_V2


async def test_an_unresolvable_read_keeps_what_its_marker_said(env):
    gone = str(uuid.uuid4())
    await _prior(
        env,
        _transcript(
            ("read_document", {"document_id": gone}, f"{GENERATED_MARKER}\nx 111"),
            ("read_document", {"document_id": str(uuid.uuid4())}, "# y\nx 222"),
        ),
        age_minutes=5,
    )
    marked, plain = await _current(env)
    assert marked.excluded is True and plain.excluded is False


def base_wctx(env):
    from tret.api.workspace import WorkspaceContext

    return WorkspaceContext(env.ws, "approver")


async def test_loading_leaves_the_documents_it_resolves_untouched(env):
    doc = _doc(env)
    env.db.add(doc)
    await env.db.commit()
    await _prior(env, _transcript(("read_document", {"document_id": str(doc.id)}, "x 1")), age_minutes=5)
    await _current(env)
    [row] = (await env.db.execute(select(Document))).scalars().all()
    assert (row.id, row.extracted_text, row.meta, row.sha256) == (doc.id, "t", doc.meta, "s")


# ── findings of the review ───────────────────────────────────────────────────
async def test_a_delegated_childs_check_loads_nothing_from_its_parents_conversation(env):
    await _prior(env, _transcript(("fetch_url", {}, "parent turn 777")), age_minutes=5)
    env.run.parent_run_id = (await _prior(env, _transcript(), age_minutes=6)).id
    await env.db.commit()
    assert await _current(env) == []


async def test_delegation_results_of_earlier_turns_are_never_loaded(env):
    leak = '{"output": "Scope 3 was 91,234 tCO2e", "grounding": {"status": "unresolved", "unsupported": ["91,234"]}}'
    await _prior(
        env,
        _transcript(
            ("spawn_subagent", {"task": "t"}, leak),
            ("delegate_parallel", {"tasks": []}, '{"results": [{"output": "Scope 3 was 91,234"}]}'),
            ("run_harness_task", {"task_type": "x"}, "Scope 3 was 91,234"),
            ("fetch_url", {}, "Page says 7,500 units"),
        ),
        age_minutes=5,
    )
    got = await _current(env)
    assert [r.name for r in got] == ["fetch_url"]
    assert unsupported_numbers("Scope 3 was 91,234 tCO2e.", _ev(*got)) == ["91,234"]
    assert {"spawn_subagent", "delegate_parallel", "run_harness_task"} == set(DELEGATION_TOOLS)


def _delegation_messages(name, result):
    return [
        Msg(role="assistant", content="", tool_calls=[ToolCall(id="d1", name=name, arguments={"task": "t"})]),
        Msg(role="tool", content=result, tool_call_id="d1", meta={}),
    ]


def test_figures_only_in_a_childs_flagged_list_are_not_evidence_in_the_run():
    child = (
        '{"status": "completed", "output": "Scope 2 was 48,213 tCO2e in 2023", '
        '"grounding": {"status": "unresolved", "unsupported": ["91,234"], "unsupported_detail": [{"value": "91,234"}], '
        '"first_unsupported": ["91,234"], "flagged": ["91,234"]}}'
    )
    ev = evidence_numbers(system="", messages=_delegation_messages("spawn_subagent", child), task_input={})
    assert unsupported_numbers("Scope 3 was 91,234 tCO2e.", ev) == ["91,234"]
    # the rest of the result keeps counting
    assert unsupported_numbers("Scope 2 was 48,213 tCO2e.", ev) == []


def test_a_batchs_nested_child_grounding_is_stripped_too():
    batch = (
        '{"results": [{"task": 1, "output": "Total 1,200 t", "grounding": {"status": "unresolved", "unsupported": ["555"]}},'
        ' {"task": 2, "output": "Total 310 t", "grounding": {"status": "clean", "unsupported": []}}]}'
    )
    ev = evidence_numbers(system="", messages=_delegation_messages("delegate_parallel", batch), task_input={})
    assert unsupported_numbers("1,200 and 310 t.", ev) == []
    assert unsupported_numbers("Also 555 t.", ev) == ["555"]


def test_a_non_json_delegation_result_counts_as_it_did():
    ev = evidence_numbers(
        system="", messages=_delegation_messages("run_harness_task", "Finding drafted: total 8,800"), task_input={}
    )
    assert unsupported_numbers("Total 8,800.", ev) == []


def test_an_earlier_run_analysis_figure_is_supported_and_listed_as_unvetted():
    reply = "The total was 4,567.5 t."
    earlier = EarlierResults([EarlierResult(name="run_analysis", content="total = 4567.5", arguments={"purpose": "sum"})])
    pool = dict(system="", messages=[], task_input={}, earlier_results=earlier)
    assert unsupported_numbers(reply, evidence_numbers(**pool)) == []
    unvetted = harness_module._unvetted_figures(
        reply, system="", messages=[], task_input={}, retrieved=[], unsupported_all=[], earlier_results=earlier
    )
    assert unvetted == ["4,567.5"]
    # a figure from an ordinary earlier read is not unvetted
    plain = EarlierResults([EarlierResult(name="read_document", content="total 4567.5")])
    assert harness_module._unvetted_figures(
        reply, system="", messages=[], task_input={}, retrieved=[], unsupported_all=[], earlier_results=plain
    ) == []


async def test_a_single_result_is_cut_at_its_limit_and_the_budget_is_spent_newest_first(env):
    assert MAX_RESULT_CHARS == 200_000
    await _prior(env, _transcript(("fetch_url", {}, "x" * 250_000)), age_minutes=10)
    [only] = await _current(env)
    assert len(only.content) == MAX_RESULT_CHARS
    # a budget smaller than two cut results keeps the newest one only
    await _prior(env, _transcript(("fetch_url", {}, "y" * 250_000)), age_minutes=5)
    got = await _current(env, max_chars=300_000)
    assert [r.content[0] for r in got] == ["y"] and len(got[0].content) == MAX_RESULT_CHARS


def test_what_earlier_results_add_is_worked_out_once_per_pool():
    earlier = EarlierResults([_read("Scope 2 total 48213")])
    first = evidence_numbers(system="", messages=[], task_input={}, earlier_results=earlier)
    assert len(earlier.memo) == 1
    again = evidence_numbers(system="", messages=[], task_input={}, earlier_results=earlier)
    assert len(earlier.memo) == 1 and set(first) == set(again) and "48213" in again
    # a different starting pool (more retrieved data) is a new entry, with the same result
    more = evidence_numbers(
        system="", messages=[], task_input={}, retrieved=[{"value": "9876"}], earlier_results=earlier
    )
    assert len(earlier.memo) == 2 and "48213" in more and "9876" in more
    # and the cache changes nothing against a plain list
    assert set(evidence_numbers(system="", messages=[], task_input={}, earlier_results=list(earlier))) == set(first)


# ── through the engine: the second chat turn's check sees the first turn's read ──
async def _second_turn(world, *, prior_messages, reply, replies=None):  # noqa: F811
    async with world.session_factory() as db:
        conv = Conversation(project_id=world.project_id, harness_id=uuid.uuid4())
        db.add(conv)
        await db.flush()
        db.add(
            Run(
                project_id=world.project_id, harness_id=uuid.uuid4(), task_type="chat", conversation_id=conv.id,
                created_by=world.user_id, status="completed", messages=prior_messages,
                created_at=NOW - timedelta(hours=1),
            )
        )
        await db.commit()
        conv_id = conv.id
    original = world.create_run

    async def with_conversation(**kw):
        run_id = await original(**kw)
        async with world.session_factory() as db:
            (await db.get(Run, run_id)).conversation_id = conv_id
            await db.commit()
        return run_id

    world.create_run = with_conversation
    provider = ReplayProvider(
        [
            ScriptedTurn(text="Checking.", tool_calls=[ScriptedCall("lookup_dataset", {"dataset": "hazard_scores", "filters": {}})]),
            *[
                ScriptedTurn(text=r)
                for r in (replies or [reply, "I do not have that figure; it is not available."])
            ],
        ]
    )
    harness_id = await world.create_harness(tool_names=["lookup_dataset", "read_document"], max_iterations=8)
    return await world.run(
        provider=provider, harness_id=harness_id, task_type="freeform", task_input={"message": "And scope 2?"}
    ), provider


async def test_the_second_turn_check_counts_the_first_turns_read(world):  # noqa: F811
    prior = _transcript(("read_document", {"document_id": DOC_ID}, "# report\nScope 2 total 48213 tCO2e"))
    result, provider = await _second_turn(world, prior_messages=prior, reply="Scope 2 was 48,213 tCO2e.")
    assert result.run.grounding["status"] == "clean"
    assert result.run.grounding["attempts"] == 0
    assert result.run.grounding["from_earlier_turns"] == ["48,213"]


async def test_the_second_turn_still_flags_what_the_first_turn_only_said(world):  # noqa: F811
    prior = _transcript(("read_document", {"document_id": DOC_ID}, "# report\nScope 1 total 120 tCO2e"), reply="Scope 2 was 48,213.")
    result, provider = await _second_turn(world, prior_messages=prior, reply="Scope 2 was 48,213 tCO2e.")
    assert result.run.grounding["attempts"] == 1
    assert result.run.grounding["first_unsupported"] == ["48,213"]
    assert result.run.grounding["from_earlier_turns"] == []
    # the repair round was offered the re-read tools, and the nudge says so
    nudge = next(m for m in provider.calls[-1].messages if "Grounding check" in (m.content or ""))
    assert "read that source again" in nudge.content
    assert {"read_document", "lookup_dataset"} <= set(provider.calls[-1].tool_names)


async def test_the_earlier_results_are_loaded_once_for_a_run_with_two_repair_rounds(world, monkeypatch):  # noqa: F811
    calls = []
    real = harness_module.load_earlier_results

    async def counting(*args, **kwargs):
        calls.append(1)
        return await real(*args, **kwargs)

    monkeypatch.setattr(harness_module, "load_earlier_results", counting)
    prior = _transcript(("read_document", {"document_id": DOC_ID}, "# report\nScope 1 total 120 tCO2e"))
    result, provider = await _second_turn(
        world,
        prior_messages=prior,
        reply="",
        replies=["Scope 2 was 48,213 tCO2e.", "Scope 2 was 48,214 tCO2e.", "Scope 2 is not available."],
    )
    assert result.run.grounding["attempts"] == 2 and result.run.grounding["status"] == "repaired"
    assert len(calls) == 1


async def test_a_run_with_no_conversation_gets_exactly_the_old_nudge(world):  # noqa: F811
    provider = ReplayProvider(
        [
            ScriptedTurn(text="Checking.", tool_calls=[ScriptedCall("lookup_dataset", {"dataset": "hazard_scores", "filters": {}})]),
            ScriptedTurn(text="Scope 2 was 48,213 tCO2e."),
            ScriptedTurn(text="I do not have that figure; it is not available."),
        ]
    )
    harness_id = await world.create_harness(tool_names=["lookup_dataset", "read_document"], max_iterations=8)
    result = await world.run(
        provider=provider, harness_id=harness_id, task_type="freeform", task_input={"message": "And scope 2?"}
    )
    assert result.run.grounding["attempts"] == 1
    nudge = next(m for m in provider.calls[-1].messages if "Grounding check" in (m.content or ""))
    assert nudge.content == grounding_nudge_message(["48,213"], can_measure_file=False, can_calculate=False)
    assert "read that source again" not in nudge.content


async def test_a_conversation_with_nothing_loaded_also_keeps_the_old_nudge(world):  # noqa: F811
    result, provider = await _second_turn(world, prior_messages=_transcript(), reply="Scope 2 was 48,213 tCO2e.")
    assert result.run.grounding["attempts"] == 1
    nudge = next(m for m in provider.calls[-1].messages if "Grounding check" in (m.content or ""))
    assert "read that source again" not in nudge.content


async def test_a_run_without_a_conversation_never_touches_the_session():
    class Untouchable:
        def begin_nested(self):
            raise AssertionError("the session must not be used")

    run = types.SimpleNamespace(id=uuid.uuid4(), conversation_id=None, parent_run_id=None)
    ctx = types.SimpleNamespace(workspace_id=uuid.uuid4())
    assert await harness_module._earlier_turn_results(Untouchable(), run, ctx) == []


async def test_a_failed_lookup_is_logged_as_a_warning_and_the_check_goes_on(env, monkeypatch, caplog):
    async def boom(*a, **k):
        raise RuntimeError("db gone")

    monkeypatch.setattr(harness_module, "load_earlier_results", boom)
    with caplog.at_level(logging.WARNING):
        got = await harness_module._earlier_turn_results(env.db, env.run, types.SimpleNamespace(workspace_id=env.ws.id))
    assert got == []
    assert any(r.levelno == logging.WARNING and "earlier-turn evidence lookup failed" in r.message for r in caplog.records)


async def test_the_harness_puts_the_read_document_id_on_the_stored_tool_message(world):  # noqa: F811
    async with world.session_factory() as db:
        doc = Document(
            project_id=world.project_id, filename="r.md", content_type="text/markdown", byte_size=20,
            storage_path="x", sha256="s", extracted_text="Scope 1 total 120 tCO2e", source_kind="upload", meta={},
        )
        db.add(doc)
        await db.commit()
        doc_id = doc.id
    provider = ReplayProvider(
        [
            ScriptedTurn(text="Reading.", tool_calls=[ScriptedCall("read_document", {"document_id": str(doc_id)})]),
            ScriptedTurn(text="Scope 1 was 120 tCO2e."),
        ]
    )
    harness_id = await world.create_harness(tool_names=["read_document"], max_iterations=6)
    result = await world.run(
        provider=provider, harness_id=harness_id, task_type="freeform", task_input={"message": "Scope 1?"}
    )
    [tool] = [m for m in result.run.messages if m["role"] == "tool"]
    assert tool["meta"][DOCUMENT_META_KEY] == str(doc_id)
