"""Single-report extraction (`evaluation/extract_one.py`): a real `Run` through `execute_direct`, with
no batch and no batch target, so it never enters a peer pool."""
# ruff: noqa: F811 - the imported fixtures are used by name as test arguments
from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from tests.extract_fakes import MD
from tests.test_batches_core import world  # noqa: F401 - fixture
from tests.test_disclosure_extract import fetch, on, run_batch, seed  # noqa: F401 - fixtures/helpers
from tret.db.models import (
    CompanyClassification,
    DisclosureReport,
    Project,
    ReportExtraction,
    ReportModule,
    Run,
)
from tret.evaluation import extract_one as eo
from tret.evaluation import pools
from tret.storage import get_store, normalised_key


def add_draft(world, *, status="normalised", ws=None):
    async def go():
        async with world.factory() as db:
            project = (await db.execute(select(Project))).scalars().first()
            doc = uuid.uuid4()
            key = normalised_key(doc, "1")
            await get_store().put(key, MD.encode())
            r = DisclosureReport(project_id=project.id, document_id=doc, is_primary=True, status=status,
                                 markdown_key=key, markdown_chars=len(MD), normaliser_version="1")
            db.add(r)
            await db.commit()
            return r.id

    return asyncio.run(go())


def extract(world, report_id, **kw):
    async def go():
        async with world.factory() as db:
            run_id = await eo.extract_report(
                db, workspace_id=kw.pop("workspace_id", world.ws.id), report_id=report_id,
                session_factory=world.factory, **kw)
        assert await eo.drain_extractions(60)
        return run_id

    return asyncio.run(go())


def test_one_report_is_extracted_as_a_real_billed_run(on):
    w = on.world
    rid = add_draft(w)
    run_id = extract(w, rid, model_policy={"objective": "eco"}, created_by=w.user.id)

    async def check(db):
        run = await db.get(Run, run_id)
        st = await eo.extraction_status(db, rid, run_id=run_id)
        exts = (await db.execute(select(ReportExtraction))).scalars().all()
        mods = (await db.execute(select(ReportModule))).scalars().all()
        return run, st, exts, mods

    run, st, exts, mods = fetch(w, check)
    assert run.task_type == "structured_call" and run.status == "completed" and run.created_by == w.user.id
    assert run.task_input["_structured_call"] is True and run.task_input["report_id"] == str(rid)
    assert "_collection_id" not in run.task_input and "_collection_target_id" not in run.task_input
    assert float(run.cost_usd) > 0 and float(run.reported_cost_usd) == pytest.approx(0.0123)
    assert run.energy_wh is not None and run.routing["structured_calls"][0]["reasoning"] == "fake router: cheapest fit"
    # the billing/post-run hook fired exactly once, for this run
    assert [(h[0], h[1]) for h in on.hooks] == [(run_id, "completed")] and on.hooks[0][2] > 0
    # modules stored, against no batch target
    (e,) = exts
    assert e.status == "extracted" and e.batch_target_id is None and e.run_id == run_id
    assert {m.module for m in mods if m.present} == {"physical_climate_risk"}
    assert all(m.text_key for m in mods if m.present)
    # the status helper
    assert st["state"] == "extracted" and st["run_status"] == "completed" and st["modules"] == ["physical_climate_risk"]
    assert st["extraction_id"] == str(e.id)


def test_the_status_is_running_while_the_run_is_in_flight_and_none_before(on):
    w = on.world
    rid = add_draft(w)
    assert fetch(w, lambda db: eo.extraction_status(db, rid))["state"] == "none"

    async def go():
        async with w.factory() as db:
            run_id = await eo.extract_report(db, workspace_id=w.ws.id, report_id=rid, session_factory=w.factory)
            first = await eo.extraction_status(db, rid, run_id=run_id)
        assert await eo.drain_extractions(60)
        async with w.factory() as db:
            return first, await eo.extraction_status(db, rid, run_id=run_id)

    first, last = asyncio.run(go())
    assert first["state"] in ("running", "extracted") and last["state"] == "extracted"


def test_a_failed_run_reports_failed(on, monkeypatch):
    w = on.world
    rid = add_draft(w)

    async def boom(**kw):
        raise RuntimeError("provider down")

    monkeypatch.setattr(on.provider, "complete_json", boom)
    run_id = extract(w, rid)
    st = fetch(w, lambda db: eo.extraction_status(db, rid, run_id=run_id))
    assert st["state"] == "failed" and st["run_status"] == "failed" and st["error"]
    assert [h[1] for h in on.hooks] == ["failed"]


def test_the_services_override_is_used(on, monkeypatch):
    w = on.world
    rid = add_draft(w)
    used = []
    real = on.provider.complete_json

    async def spy(**kw):
        used.append(kw["model"])
        return await real(**kw)

    from tret.engine.routed_call import CallServices
    from tret.providers.catalog import get_catalog
    from tests.extract_fakes import FakeRouter

    spy_provider = SimpleNamespace(complete_json=spy)
    svc = CallServices(SimpleNamespace(get=lambda n: spy_provider), FakeRouter(), get_catalog())
    extract(w, rid, services=svc)
    assert used


def test_refusals(on, monkeypatch):
    w = on.world
    rid = add_draft(w)
    raised = []

    async def go(**kw):
        async with w.factory() as db:
            try:
                await eo.extract_report(db, session_factory=w.factory, **{"workspace_id": w.ws.id, "report_id": rid, **kw})
            except eo.ExtractOneError as e:
                raised.append((e.status, str(e), e.code))

    asyncio.run(go(workspace_id=uuid.uuid4()))  # another workspace's report is not found
    asyncio.run(go(report_id=uuid.uuid4()))
    asyncio.run(go(model_policy={"mode": "pin", "model": "x"}))  # never a pin
    pending = add_draft(w, status="quarantined")
    asyncio.run(go(report_id=pending))
    monkeypatch.setattr(eo, "extract_enabled", lambda *a, **k: False)
    asyncio.run(go())
    assert [r[0] for r in raised] == [404, 404, 422, 409, 409]
    assert [r[2] for r in raised] == ["not_found", "not_found", "bad_policy", "not_normalised", "off"]
    assert "not normalised" in raised[3][1] and "TRET_DISCLOSURE_EXTRACT" in raised[4][1]
    assert fetch(w, lambda db: db.execute(select(Run))).scalars().all() == []


def test_a_single_extraction_never_enters_a_peer_pool(on):
    w = on.world
    src_id, _tids = seed(w)

    async def classify(db):
        from tret.services import peer_taxonomy as pt

        for cik, n in (("320001", "alpha"), ("320002", "beta")):
            db.add(CompanyClassification(workspace_id=w.ws.id, company_key_type="cik", company_key=pt.normalise_cik(cik),
                                         nace_group="64.1", nace_division="64", cluster="banks", nace_section="K",
                                         taxonomy_version="x", source="sec_sic"))
        await db.commit()

    fetch(w, classify)
    run_batch(w, src_id)
    draft = add_draft(w)
    extract(w, draft)

    async def cands(db):
        out, unclassified, _ = await pools._candidates(
            db, workspace_id=w.ws.id, module_set="kith-climate@0.1", module="physical_climate_risk", batch_ids=None)
        exts = (await db.execute(select(ReportExtraction))).scalars().all()
        return out, unclassified, exts

    out, unclassified, exts = fetch(w, cands)
    assert len(exts) == 3 and sum(e.batch_target_id is None for e in exts) == 1
    assert draft not in {c.report_id for c in out}
    # the two batch reports carry the same text, so one is dropped as a duplicate; the draft (the newest
    # extraction, same text again) neither takes its place nor is counted
    assert len(out) == 1 and unclassified == 0


def test_a_batch_report_or_a_pool_member_is_not_a_standalone_draft(on):
    from tret.db.models import PeerPoolMember, PeerPoolSnapshot

    w = on.world
    src_id, _tids = seed(w)
    run_batch(w, src_id)

    def refuse(report_id):
        async def go():
            async with w.factory() as db:
                with pytest.raises(eo.ExtractOneError) as e:
                    await eo.extract_report(db, workspace_id=w.ws.id, report_id=report_id, session_factory=w.factory)
                return e.value.status, str(e.value), e.value.code

        return asyncio.run(go())

    batch_report = fetch(w, lambda db: db.execute(
        select(DisclosureReport).where(DisclosureReport.batch_target_id.is_not(None)).limit(1))).scalars().first()
    status, msg, code = refuse(batch_report.id)
    assert status == 409 and "standalone" in msg and code == "batch_report"

    # the report row lost its link but an extraction of it still belongs to a batch target
    async def unlink(db):
        r = await db.get(DisclosureReport, batch_report.id)
        r.batch_target_id = None
        await db.commit()

    fetch(w, unlink)
    assert refuse(batch_report.id)[0] == 409

    # a draft a peer pool snapshot captured
    draft = add_draft(w)

    async def pool(db):
        snap = PeerPoolSnapshot(workspace_id=w.ws.id, taxonomy_version="x", rule="r")
        db.add(snap)
        await db.flush()
        db.add(PeerPoolMember(snapshot_id=snap.id, disclosure_report_id=draft, pool_key="division:64", pool_level="division"))
        await db.commit()

    fetch(w, pool)
    assert refuse(draft)[0] == 409 and refuse(draft)[2] == "pool_member"
    clean = add_draft(w)
    extract(w, clean)  # an untouched draft still extracts


def test_a_second_extraction_of_a_report_with_one_in_flight_is_refused(on):
    w = on.world
    rid = add_draft(w)
    other = add_draft(w)

    async def go():
        async with w.factory() as db:
            first = await eo.extract_report(db, workspace_id=w.ws.id, report_id=rid, session_factory=w.factory)
            with pytest.raises(eo.ExtractOneError) as e:
                await eo.extract_report(db, workspace_id=w.ws.id, report_id=rid, session_factory=w.factory)
            # another report is not blocked
            second = await eo.extract_report(db, workspace_id=w.ws.id, report_id=other, session_factory=w.factory)
        assert await eo.drain_extractions(60)
        return first, second, e.value

    first, second, err = asyncio.run(go())
    assert err.status == 409 and err.code == "already_extracting" and "already queued or running" in str(err) and str(first) in str(err)
    assert first != second
    runs = fetch(w, lambda db: db.execute(select(Run))).scalars().all()
    assert len(runs) == 2 and {r.status for r in runs} == {"completed"}
    # once it is finished a retry is allowed again
    assert extract(w, rid)


def test_an_extraction_cancelled_by_shutdown_is_interrupted_not_failed(on, monkeypatch):
    w = on.world
    rid = add_draft(w)
    real = on.provider.complete_json

    async def run():
        gate = asyncio.Event()

        async def slow(**kw):
            gate.set()
            await asyncio.sleep(30)
            return await real(**kw)

        monkeypatch.setattr(on.provider, "complete_json", slow)
        async with w.factory() as db:
            run_id = await eo.extract_report(db, workspace_id=w.ws.id, report_id=rid, session_factory=w.factory)
        await asyncio.wait_for(gate.wait(), 10)
        assert await eo.drain_extractions(0.05) is False  # still in flight at the deadline
        assert await eo.cancel_extractions(5) == 1
        assert await eo.drain_extractions(1) is True
        async with w.factory() as db:
            return run_id, await eo.extraction_status(db, rid, run_id=run_id)

    run_id, st = asyncio.run(run())
    assert st["state"] == "interrupted" and st["run_status"] == "cancelled" and st["error"] == "interrupted by shutdown"
    assert eo.INTERRUPTED_ERROR == "interrupted by shutdown"
    # a retry is possible and succeeds
    monkeypatch.setattr(on.provider, "complete_json", real)
    retry = extract(w, rid)
    assert fetch(w, lambda db: eo.extraction_status(db, rid, run_id=retry))["state"] == "extracted"


def test_the_app_shutdown_path_drains_and_cancels_extractions():
    import inspect

    from tret import main

    src = inspect.getsource(main.lifespan)
    assert "extract_one.drain_extractions" in src and "extract_one.cancel_extractions" in src
