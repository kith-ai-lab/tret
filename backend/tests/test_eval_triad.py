"""The triad mechanism: pure functions and one juror call through the frozen jury (fake provider, no network)."""
# ruff: noqa: F811 - imported fixtures are used by name as test arguments
from __future__ import annotations

import asyncio
import hashlib
import random
import uuid

import pytest
from jsonschema import Draft202012Validator
from sqlalchemy import select

from tests.test_batches_core import world  # noqa: F401 - fixture
from tests.test_eval_tournament import COST, client, corpus, env, fetch  # noqa: F401 - fixtures and helpers
from tests.test_eval_tournament_hardening import start_only
from tests.test_route_jury import no_router_call  # noqa: F401 - autouse fixture
from tret.batches.rubrics import JUROR_KEY, STRUCTURED_CALL_KEY, is_judge_run
from tret.db.models import EvalTournament, Project, Run
from tret.engine.extensions import get_extension_registry
from tret.evaluation import jury, triad as tr
from tret.evaluation.juror import JUROR_PROMPT_VERSION, build_juror_messages
from tret.evaluation.modules import Module
from tret.evaluation.ratings import ELO_PER_NAT, Rating, bands, fit_bradley_terry
from tret.providers.base import JsonCompletion, Usage

MOD = Module(slug="scope_one", title="Scope 1 emissions", definition="Direct emissions.", include=["boilers"], exclude=["travel"])


# ── prompt ───────────────────────────────────────────────────────────────────────────────────────
def test_juror_prompt_is_byte_identical_after_the_helper_refactor():
    assert JUROR_PROMPT_VERSION == "juror-v1"
    full = Module(slug="m1", title="Scope 1 emissions", definition="Direct emissions.", include=["a", "b"], exclude=["c"])
    bare = Module(slug="m2", title="T", definition="D")
    got = [hashlib.sha256("\x00".join(build_juror_messages(m, "one", "two")).encode()).hexdigest() for m in (full, bare)]
    assert got == [
        "d0bb3dd30485047dae17fd3f02d54c248f5e5cf9a36cae2f7c486d065c385e11",
        "fd1a4f5ecb5442f5d08abb8c724c5116777d1856e897779219c7aa5e8ced789a",
    ]


def test_triad_messages_quote_three_texts_and_reuse_the_topic_and_criteria():
    system, user = tr.build_triad_messages(MOD, ["alpha", "beta", "gamma"])
    for letter, text in zip("ABC", ("alpha", "beta", "gamma")):
        assert f"<<<TEXT {letter} START>>>\n{text}\n<<<TEXT {letter} END>>>" in user
    assert "Topic: Scope 1 emissions" in system and "- boilers" in system and "- travel" in system
    assert "Specificity" in system and "Candour" in system and "not by length" in system
    with pytest.raises(ValueError):
        tr.build_triad_messages(MOD, ["a", "b"])


def test_schema_accepts_good_answers_and_refuses_bad_ones():
    v = Draft202012Validator(tr.TRIAD_SCHEMA)
    assert v.is_valid({"order": ["B", "A", "C"], "confidence": "lean", "rationale": "x"})
    for bad in (
        {"order": ["A", "A", "C"], "confidence": "clear", "rationale": "x"},
        {"order": ["A", "B"], "confidence": "clear", "rationale": "x"},
        {"order": ["A", "B", "D"], "confidence": "clear", "rationale": "x"},
        {"order": ["A", "B", "C"], "confidence": "sure", "rationale": "x"},
        {"order": ["A", "B", "C"], "confidence": "clear", "rationale": "x" * 401},
        {"order": ["A", "B", "C"], "confidence": "clear"},
        {"order": ["A", "B", "C"], "confidence": "clear", "rationale": "x", "extra": 1},
    ):
        assert not v.is_valid(bad), bad


# ── parse and pairwise ───────────────────────────────────────────────────────────────────────────
def test_parse_triad_maps_letters_to_items_and_rejects_malformed():
    labels = ["draft", "p1", "p2"]  # shown as A, B, C
    assert tr.parse_triad({"order": ["C", "A", "B"]}, labels) == ["p2", "draft", "p1"]
    assert tr.parse_triad({"order": [" b", "a", "c"]}, labels) == ["p1", "draft", "p2"]
    for bad in ({}, {"order": "ABC"}, {"order": ["A", "B"]}, {"order": ["A", "A", "B"]}, {"order": ["A", "B", "D"]},
                {"order": ["A", "B", 3]}, {"order": None}):
        assert tr.parse_triad(bad, labels) is None
    assert tr.parse_triad({"order": ["A", "B", "C"]}, ["x", "y"]) is None
    assert tr.parse_triad("nope", labels) is None  # type: ignore[arg-type]


def test_pairwise_from_order_scores_the_focus_against_each_other_item():
    assert tr.pairwise_from_order(["draft", "p1", "p2"], "draft") == [("p1", 1.0), ("p2", 1.0)]
    assert tr.pairwise_from_order(["p1", "draft", "p2"], "draft") == [("p1", 0.0), ("p2", 1.0)]
    assert tr.pairwise_from_order(["p1", "p2", "draft"], "draft") == [("p1", 0.0), ("p2", 0.0)]
    with pytest.raises(ValueError):
        tr.pairwise_from_order(["a", "b", "c"], "draft")


# ── fit ──────────────────────────────────────────────────────────────────────────────────────────
def test_fit_fixed_peers_without_outcomes_returns_the_prior():
    assert tr.fit_fixed_peers(1480.0, 120.0, []) == (1480.0, 120.0)
    with pytest.raises(ValueError):
        tr.fit_fixed_peers(1500.0, 0.0, [])


def test_fit_fixed_peers_moves_toward_wins_and_shrinks_se_with_more_outcomes():
    r0, s0 = tr.fit_fixed_peers(1500.0, 150.0, [])
    r1, s1 = tr.fit_fixed_peers(1500.0, 150.0, [(1500.0, 1.0)])
    r2, s2 = tr.fit_fixed_peers(1500.0, 150.0, [(1500.0, 1.0), (1550.0, 1.0)])
    l1, _ = tr.fit_fixed_peers(1500.0, 150.0, [(1500.0, 0.0)])
    assert r0 < r1 < r2 and l1 < r0
    assert s0 > s1 > s2 > 0
    # a win against a much stronger peer moves the rating further than a win against an equal one
    assert tr.fit_fixed_peers(1500.0, 150.0, [(1800.0, 1.0)])[0] > r1
    assert tr.fit_fixed_peers(1500.0, 150.0, [(1500.0, 0.5)])[0] == pytest.approx(1500.0)


def test_fit_fixed_peers_matches_the_pairwise_fit_when_the_opponents_are_pinned_by_a_tight_prior():
    """Same scale and logistic as ratings.fit_bradley_terry: a 2-item fit with a wide-prior opponent, versus the
    1-D fit against that opponent's fitted rating, agree on the direction and size order of magnitude."""
    fit = fit_bradley_terry(["x", "y"], [("x", "y", 1.0)] * 3 + [("x", "y", 0.0)])
    gap = fit["x"].rating - fit["y"].rating
    r, _ = tr.fit_fixed_peers(fit["y"].rating, 200.0, [(fit["y"].rating, 1.0)] * 3 + [(fit["y"].rating, 0.0)])
    assert r > fit["y"].rating and gap > 0
    # exact logistic: with a flat-ish prior, 3 wins in 4 vs an equal peer is a 400/ln(10) * ln(3) point lead
    r_flat, _ = tr.fit_fixed_peers(1500.0, 1e6, [(1500.0, 0.75)] * 4)
    assert r_flat == pytest.approx(1500.0 + ELO_PER_NAT * 1.0986122886681098, abs=0.01)


# ── bands ────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("n", [5, 12, 49, 50, 77])
def test_band_for_rating_agrees_with_ratings_bands_for_members(n):
    vals = [1400.0 + 7 * i for i in range(n)]
    vals[3] = vals[4]  # a tie
    ratings = {f"i{i}": Rating(f"i{i}", v, 10.0, v - 16, v + 16, 1, 0.5) for i, v in enumerate(vals)}
    kind, _ = next(iter(bands(ratings).values()))
    assert tr.band_kind_for(n) == kind
    for item, (_, band) in bands(ratings).items():
        assert tr.band_for_rating(ratings[item].rating, vals, kind) == band, item


def test_band_for_rating_places_outsiders_and_handles_edges():
    pool = [1000.0 + 10 * i for i in range(10)]
    assert tr.band_for_rating(0.0, pool, "quintile") == 1
    assert tr.band_for_rating(9999.0, pool, "quintile") == 5
    assert tr.band_for_rating(9999.0, pool, "decile") == 10
    assert tr.band_for_rating(1044.0, pool, "decile") == 5  # between members 4 and 5
    assert [tr.band_for_rating(r, pool, "quintile") for r in (1000, 1090)] == [1, 5]
    with pytest.raises(ValueError):
        tr.band_for_rating(1.0, [], "quintile")


# ── starting estimate ────────────────────────────────────────────────────────────────────────────
def pool_of(n=11, step=10.0):
    return [{"id": f"p{i}", "rating": 1400.0 + step * i, "claim_density": float(i)} for i in range(n)]


def test_starting_estimate_uses_the_density_percentile_and_interpolates():
    pool = pool_of()
    mu_lo, sd = tr.starting_estimate(-1.0, pool)
    mu_hi, _ = tr.starting_estimate(99.0, pool)
    mu_mid, _ = tr.starting_estimate(5.0, pool)  # mid-rank percentile 0.5 -> the median rating
    assert mu_lo == pytest.approx(1400.0 + 10 * 0.5 * 0.0)  # 0 below -> percentile 0
    assert mu_hi == pytest.approx(1500.0)
    assert mu_mid == pytest.approx(1450.0)
    assert sd == pytest.approx(max(50.0, 10 * (sum((i - 5) ** 2 for i in range(11)) / 10) ** 0.5))
    between, _ = tr.starting_estimate(5.5, pool)
    assert mu_mid < between < tr.starting_estimate(6.5, pool)[0]


def test_starting_estimate_floors_the_sd_and_falls_back_to_the_median():
    tight = pool_of(step=1.0)
    assert tr.starting_estimate(3.0, tight)[1] == 50.0
    pool = pool_of(5)
    median = 1420.0
    assert tr.starting_estimate(None, pool)[0] == median
    no_dens = [{"id": p["id"], "rating": p["rating"], "claim_density": None} for p in pool]
    assert tr.starting_estimate(3.0, no_dens)[0] == median
    assert tr.starting_estimate(3.0, [{"id": "a", "rating": 1510.0, "claim_density": 2.0}]) == (1510.0, 50.0)
    with pytest.raises(ValueError):
        tr.starting_estimate(1.0, [])


# ── pick peers ───────────────────────────────────────────────────────────────────────────────────
def test_pick_peers_takes_the_nearest_above_and_below_and_never_reuses():
    pool = pool_of(11, step=10.0)  # 1400 .. 1500
    hi, lo = tr.pick_peers(1450.0, 20.0, pool, set(), random.Random(1))
    assert (hi["id"], lo["id"]) == ("p6", "p4")  # >= 1460 and <= 1440
    hi, lo = tr.pick_peers(1450.0, 20.0, pool, {"p6", "p4"}, random.Random(1))
    assert (hi["id"], lo["id"]) == ("p7", "p3")


def test_pick_peers_falls_back_to_the_two_nearest_when_a_side_is_empty():
    pool = pool_of(11, step=10.0)
    a, b = tr.pick_peers(2000.0, 20.0, pool, set(), random.Random(1))  # nothing above
    assert {a["id"], b["id"]} == {"p10", "p9"} and a["rating"] > b["rating"]
    a, b = tr.pick_peers(100.0, 20.0, pool, set(), random.Random(1))  # nothing below
    assert {a["id"], b["id"]} == {"p0", "p1"}
    # everything sits between the two targets
    close = [{"id": "x", "rating": 1451.0}, {"id": "y", "rating": 1449.0}, {"id": "z", "rating": 1470.0}]
    a, b = tr.pick_peers(1450.0, 200.0, close, set(), random.Random(1))
    assert {a["id"], b["id"]} == {"x", "y"}


def test_pick_peers_none_when_fewer_than_two_remain_and_ties_follow_the_rng():
    pool = pool_of(3)
    assert tr.pick_peers(1400.0, 10.0, pool, {"p0", "p1"}, random.Random(0)) is None
    assert tr.pick_peers(1400.0, 10.0, [], set(), random.Random(0)) is None
    twins = [{"id": f"t{i}", "rating": 1500.0} for i in range(6)] + [{"id": "low", "rating": 1000.0}]
    seen = {tr.pick_peers(1500.0, 0.0, twins, set(), random.Random(s))[0]["id"] for s in range(20)}
    assert len(seen) > 1
    a1 = tr.pick_peers(1500.0, 0.0, twins, set(), random.Random(3))
    a2 = tr.pick_peers(1500.0, 0.0, twins, set(), random.Random(3))
    assert a1 == a2 and a1[0]["id"] != a1[1]["id"]


# ── pool key ─────────────────────────────────────────────────────────────────────────────────────
def test_pool_key_for_walks_the_ladder_with_the_regime():
    from tret import taxonomy
    lad = taxonomy.ladder("26")
    div, cl, sec = f"division:{lad['division']}", f"cluster:{lad['cluster']}", f"section:{lad['section']}"
    assert tr.pool_key_for("26", "csrd", {f"{div}|csrd", f"{div}|uk", cl}) == f"{div}|csrd"
    assert tr.pool_key_for("26.11", "uk", {div, cl, sec}) == div  # unsplit division key
    assert tr.pool_key_for("26", "csrd", {f"{cl}|csrd", sec}) == f"{cl}|csrd"  # division absent: next rung
    # the draft's own division comes first: another regime's division pool beats a lower rung's matching regime
    assert tr.pool_key_for("26", "us", {f"{div}|csrd", f"{cl}|us"}) == f"{div}|csrd"
    assert tr.pool_key_for("26", "us", {sec}) == sec
    # no key with the regime anywhere: any regime on the same ladder, division first
    assert tr.pool_key_for("26", "us", {f"{div}|uk", f"{div}|csrd", f"{cl}|us2"}) == f"{div}|csrd"
    # at one level: this regime, then unsplit, then another regime in the order csrd, uk, us, other
    assert tr.pool_key_for("26", "us", {f"{div}|us", div, f"{div}|csrd"}) == f"{div}|us"
    assert tr.pool_key_for("26", "us", {div, f"{div}|csrd", f"{cl}|us"}) == div
    assert tr.pool_key_for("26", "csrd", {f"{div}|other", f"{div}|us", f"{div}|uk"}) == f"{div}|uk"
    assert tr.pool_key_for("26", "uk", {f"{div}|other", f"{div}|us"}) == f"{div}|us"
    assert tr.pool_key_for("26", "csrd", {f"{div}|other", f"{cl}|csrd", sec}) == f"{div}|other"
    # only a missing division climbs: cluster with the same three steps, then section
    assert tr.pool_key_for("26", "us", {f"{cl}|csrd", cl, sec}) == cl
    assert tr.pool_key_for("26", "us", {f"{cl}|uk", f"{sec}|us"}) == f"{cl}|uk"
    assert tr.pool_key_for("26", "us", {"division:99", "cluster:other"}) is None
    assert tr.pool_key_for(None, "us", {div}) is None
    assert tr.pool_key_for("not-a-code", "us", {div}) is None


# ── judge_triad ──────────────────────────────────────────────────────────────────────────────────
class FakeTriad:
    """Orders the three texts by their hidden STRENGTH=n token, best first; records every prompt."""

    def __init__(self, answer=None):
        self.calls: list[dict] = []
        self.answer = answer

    async def complete_json(self, **kw):
        self.calls.append(kw)
        if self.answer is not None:
            payload = self.answer
        else:
            import re
            s = [int(x) for x in re.findall(r"STRENGTH=(\d+)", kw["prompt"])]
            assert len(s) == 3, kw["prompt"]
            letters = sorted("ABC", key=lambda c: -s["ABC".index(c)])
            payload = {"order": letters, "confidence": "clear", "rationale": "more specific"}
        return JsonCompletion(payload=payload, usage=Usage(1000, 100, reported_cost_usd=COST), model=kw["model"], served_by="fake")


@pytest.fixture
def started(env):
    corpus(env.world)
    tid, _owner = start_only(env)
    t = fetch(env.world, lambda db: db.get(EvalTournament, tid))
    project = fetch(env.world, lambda db: db.execute(select(Project.id).limit(1)))
    return env, t, project.scalar_one()


def run_triad(env, t, project_id, **kw):
    args = dict(
        workspace_id=env.world.ws.id, project_id=project_id, tournament_id=t.id, freeze_id=t.freeze_id, juror_index=1,
        module=MOD, texts=["Zorblax1 Industries said STRENGTH=1 at zorblax1.example.com", "plain STRENGTH=3", "other STRENGTH=2"],
        labels=["draft", "p1", "p2"], mask_names_per_text=[["Zorblax1 Industries"], [], ["Peer Two"]],
        mask_domains_per_text=[["zorblax1.example.com"], [], []], session_factory=env.world.factory,
    )
    args.update(kw)
    return asyncio.run(tr.judge_triad(**args))


def test_judge_triad_runs_one_frozen_juror_call_as_a_real_run(started):
    env, t, project_id = started
    fake = FakeTriad()
    env.juror.complete_json = fake.complete_json
    hooked: list = []

    async def hook(db, run, workspace_id):
        hooked.append((run.id, run.status, workspace_id))

    registry = get_extension_registry()
    registry.add_post_run_hook(hook)
    try:
        out = run_triad(env, t, project_id, task_input_extra={"_triad_run": "r1"})
    finally:
        registry._post_run_hooks.remove(hook)

    # the answer, in canonical ids: STRENGTH 1, 3, 2 shown as A, B, C -> B, C, A best first
    assert out["status"] == "completed" and out["order"] == ["p1", "p2", "draft"]
    assert out["confidence"] == "clear" and out["rationale"] == "more specific" and out["error"] is None
    assert out["cost_usd"] == pytest.approx(float(COST))
    freeze = fetch(env.world, lambda db: db.get(jury.RoutingFreeze, t.freeze_id))
    picks = freeze.selection["picks"]
    assert out["model"] == picks[1 % len(picks)]["model"]  # the frozen juror at juror_index, nothing routed around it
    assert out["model"].endswith(fake.calls[-1]["model"])  # the provider call carries the frozen model, unprefixed

    # masking: the company name and its domain never reach the prompt, nor does a peer's name
    prompt = fake.calls[-1]["prompt"]
    assert "Zorblax1" not in prompt and "zorblax1.example.com" not in prompt
    assert "<<<TEXT A START>>>" in prompt and "<<<TEXT C END>>>" in prompt
    assert sum(out["mask_counts"]) >= 2

    # a real Run, filed under the jury harness with the markers, and the post-run hook fired once
    run = fetch(env.world, lambda db: db.get(Run, out["run_id"]))
    assert run.status == "completed" and run.project_id == project_id
    ti = run.task_input
    assert ti[JUROR_KEY] is True and ti[STRUCTURED_CALL_KEY] is True and ti["_eval_triad"] is True
    assert ti["_eval_triad_tournament"] == str(t.id) and ti["_triad_run"] == "r1"
    assert is_judge_run(ti)  # never router evidence
    assert hooked == [(run.id, "completed", env.world.ws.id)]


def test_judge_triad_rotates_the_frozen_jury_by_index(started):
    env, t, project_id = started
    fake = FakeTriad()
    env.juror.complete_json = fake.complete_json
    freeze = fetch(env.world, lambda db: db.get(jury.RoutingFreeze, t.freeze_id))
    picks = [p["model"] for p in freeze.selection["picks"]]
    got = [run_triad(env, t, project_id, juror_index=i)["model"] for i in range(len(picks) + 1)]
    assert got == picks + [picks[0]]


def test_judge_triad_reports_a_malformed_answer_without_an_order(started):
    env, t, project_id = started
    env.juror.complete_json = FakeTriad(answer={"order": ["A", "A", "B"], "confidence": "clear", "rationale": "x"}).complete_json
    out = run_triad(env, t, project_id)
    assert out["order"] is None and out["error"] and out["run_id"]


def test_judge_triad_rejects_foreign_ids_and_bad_shapes(started):
    env, t, project_id = started
    with pytest.raises(ValueError):
        run_triad(env, t, project_id, workspace_id=uuid.uuid4())
    with pytest.raises(ValueError):
        run_triad(env, t, project_id, freeze_id=uuid.uuid4())
    with pytest.raises(ValueError):
        run_triad(env, t, project_id, texts=["a", "b"], labels=["a", "b"], mask_names_per_text=[[], []], mask_domains_per_text=[[], []])


def test_module_never_names_a_model_or_engine_two():
    import inspect
    src = inspect.getsource(tr)
    assert "credibility" not in src.lower() and "sealed" not in src.lower() and "divergence" not in src.lower()


# ── review fixes: freeze/project validation, dropped families, outage ───────────────────────────
def test_judge_triad_refuses_a_freeze_that_is_not_the_tournaments_and_a_foreign_project(started):
    env, t, project_id = started
    env.juror.complete_json = FakeTriad().complete_json

    async def other_freeze(db):
        f = await db.get(jury.RoutingFreeze, t.freeze_id)
        g = jury.RoutingFreeze(
            workspace_id=f.workspace_id, purpose=f.purpose, pass_ref="another-pass", model_policy=f.model_policy,
            k=f.k, selection=f.selection,
        )
        db.add(g)
        await db.commit()
        return g.id

    async def foreign_project(db):
        from tret.db.models import Workspace
        w = Workspace(name="elsewhere")
        db.add(w)
        await db.flush()
        pr = Project(workspace_id=w.id, name="theirs")
        db.add(pr)
        await db.commit()
        return pr.id

    async def go():
        async with env.world.factory() as db:
            return await other_freeze(db), await foreign_project(db)

    other, theirs = asyncio.run(go())
    with pytest.raises(ValueError, match="not the one"):
        run_triad(env, t, project_id, freeze_id=other)
    with pytest.raises(ValueError, match="no project"):
        run_triad(env, t, project_id=theirs)
    with pytest.raises(ValueError, match="no project"):
        run_triad(env, t, project_id=uuid.uuid4())
    assert env.juror.calls == [] or all("STRENGTH" not in c["prompt"] for c in env.juror.calls)


def test_judge_triad_skips_the_tournaments_dropped_families(started):
    env, t, project_id = started
    env.juror.complete_json = FakeTriad().complete_json
    freeze = fetch(env.world, lambda db: db.get(jury.RoutingFreeze, t.freeze_id))
    picks = freeze.selection["picks"]
    assert len({p["family"] for p in picks}) == len(picks) >= 2

    async def drop(db):
        row = await db.get(EvalTournament, t.id)
        row.dropped_families = [picks[0]["family"]]
        await db.commit()

    async def go():
        async with env.world.factory() as db:
            await drop(db)

    asyncio.run(go())
    live = [p["model"] for p in picks[1:]]
    got = [run_triad(env, t, project_id, juror_index=i)["model"] for i in range(len(live) + 1)]
    assert got == live + [live[0]] and picks[0]["model"] not in got


def test_judge_triad_classifies_outages_like_the_tournament(started):
    from tests.test_eval_tournament_hardening import with_gate
    from tret.engine.extensions import GateResult

    env, t, project_id = started
    env.juror.complete_json = FakeTriad().complete_json
    assert run_triad(env, t, project_id)["outage"] is None

    async def refuse(db, run, ws):
        return GateResult(False, "insufficient_credits", "no credits")

    with with_gate(refuse):
        out = run_triad(env, t, project_id)
    assert out["status"] != "completed" and out["outage"] == "credits" and out["order"] is None

    freeze = fetch(env.world, lambda db: db.get(jury.RoutingFreeze, t.freeze_id))
    gone = env.cat._static.pop(freeze.selection["picks"][0]["model"])  # the frozen model is unreachable
    try:
        out = run_triad(env, t, project_id, juror_index=0)
    finally:
        env.cat._static[gone.id] = gone
    assert out["outage"] == "juror_unavailable" and out["order"] is None

    env.juror.complete_json = FakeTriad(answer={"order": ["A", "A", "B"], "confidence": "clear", "rationale": "x"}).complete_json
    assert run_triad(env, t, project_id)["outage"] is None  # a malformed answer is not an outage


def test_task_input_extras_can_never_override_the_markers(started):
    env, t, project_id = started
    env.juror.complete_json = FakeTriad().complete_json
    out = run_triad(env, t, project_id, task_input_extra={
        "_eval_triad": False, "_eval_juror": False, "_structured_call": False,
        "_eval_triad_tournament": "forged", "_triad_run": "r9",
    })
    run = fetch(env.world, lambda db: db.get(Run, out["run_id"]))
    ti = run.task_input
    assert ti[JUROR_KEY] is True and ti[STRUCTURED_CALL_KEY] is True and ti["_eval_triad"] is True
    assert ti["_eval_triad_tournament"] == str(t.id) and ti["_triad_run"] == "r9"
