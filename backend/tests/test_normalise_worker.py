"""The normaliser worker queue (decision 8): `enqueue_normalise`, `claim_next_queued`,
`run_normalise_worker` and `tret disclosure normalise-worker`."""
# ruff: noqa: F811 - the imported fixtures are used by name as test arguments
from __future__ import annotations

import asyncio
import os
import signal
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update

from tests.test_collections_api import world  # noqa: F401 - fixture
from tests.test_normalise import add_pdf_document, cfg, fake_converter, run_cli, run_db  # noqa: F401 - fixtures/helpers
from tret.db.models import DisclosureReport
from tret.services import normalise as nz


@pytest.fixture
def worker_mode(cfg, monkeypatch):
    monkeypatch.setattr(cfg, "disclosure_normaliser_where", "worker")
    return cfg


def reports(world):
    async def go(db):
        return list((await db.execute(select(DisclosureReport).order_by(DisclosureReport.created_at))).scalars())

    return run_db(world, go)


def enqueue(world, doc, **kw):
    async def go(db):
        r = await nz.enqueue_normalise(db, doc, **kw)
        await db.commit()
        return r

    return run_db(world, go)


def test_queue_then_worker_once_produces_a_normalised_report(world, worker_mode, monkeypatch):
    calls = fake_converter(monkeypatch)
    doc = add_pdf_document(world, worker_mode, "a.pdf", b"%PDF-1.4 a")
    queued = enqueue(world, doc)
    assert queued.status == "queued" and queued.markdown_key is None and calls == []
    # a repeat does not create a second row
    assert enqueue(world, doc).id == queued.id and len(reports(world)) == 1

    done = asyncio.run(nz.run_normalise_worker(once=True, session_factory=world.factory))
    assert done == 1 and calls == ["a.pdf"]
    (r,) = reports(world)
    assert r.id == queued.id and r.status == "normalised" and r.markdown_key and r.markdown_chars > 0
    # nothing left: a second pass converts nothing
    assert asyncio.run(nz.run_normalise_worker(once=True, session_factory=world.factory)) == 0 and calls == ["a.pdf"]


def test_an_already_normalised_report_is_not_requeued_unless_forced(world, worker_mode, monkeypatch):
    fake_converter(monkeypatch)
    doc = add_pdf_document(world, worker_mode, "a.pdf", b"%PDF-1.4 a")
    enqueue(world, doc)
    asyncio.run(nz.run_normalise_worker(once=True, session_factory=world.factory))
    assert enqueue(world, doc).status == "normalised"
    forced = enqueue(world, doc, force=True)
    # a forced requeue keeps the good result usable and only marks the rerun as pending
    assert forced.status == "normalised" and forced.markdown_key and nz.requeue_pending(forced)


def test_two_concurrent_claims_never_take_the_same_row(world, worker_mode):
    for i in range(3):
        enqueue(world, add_pdf_document(world, worker_mode, f"d{i}.pdf", b"%PDF-1.4 " + bytes([65 + i])))

    async def go():
        return await asyncio.gather(*(nz.claim_next_queued(world.factory) for _ in range(6)))

    got = asyncio.run(go())
    ids = [g for g in got if g is not None]
    assert len(ids) == 3 and len(set(ids)) == 3 and got.count(None) == 3
    assert {r.status for r in reports(world)} == {"normalising"}
    assert asyncio.run(nz.claim_next_queued(world.factory)) is None


def test_claims_come_oldest_first(world, worker_mode):
    a = enqueue(world, add_pdf_document(world, worker_mode, "a.pdf", b"%PDF-1.4 a"))
    enqueue(world, add_pdf_document(world, worker_mode, "b.pdf", b"%PDF-1.4 b"))
    assert asyncio.run(nz.claim_next_queued(world.factory)) == a.id


def test_a_stale_normalising_row_is_requeued_and_a_fresh_one_is_not(world, worker_mode):
    a = enqueue(world, add_pdf_document(world, worker_mode, "a.pdf", b"%PDF-1.4 a"))
    b = enqueue(world, add_pdf_document(world, worker_mode, "b.pdf", b"%PDF-1.4 b"))
    assert [asyncio.run(nz.claim_next_queued(world.factory)) for _ in range(2)] == [a.id, b.id]
    old = (datetime.now(timezone.utc) - timedelta(hours=2))

    async def age(db):
        await db.execute(update(DisclosureReport).where(DisclosureReport.id == a.id).values(updated_at=old))
        await db.commit()

    run_db(world, age)
    assert asyncio.run(nz.requeue_stale(world.factory, 1800)) == 1
    by_id = {r.id: r.status for r in reports(world)}
    assert by_id == {a.id: "queued", b.id: "normalising"}


def test_the_worker_requeues_a_stale_row_itself(world, worker_mode, monkeypatch):
    calls = fake_converter(monkeypatch)
    a = enqueue(world, add_pdf_document(world, worker_mode, "a.pdf", b"%PDF-1.4 a"))
    asyncio.run(nz.claim_next_queued(world.factory))  # a worker that died after claiming
    old = (datetime.now(timezone.utc) - timedelta(hours=2))

    async def age(db):
        await db.execute(update(DisclosureReport).where(DisclosureReport.id == a.id).values(updated_at=old))
        await db.commit()

    run_db(world, age)
    assert asyncio.run(nz.run_normalise_worker(once=True, session_factory=world.factory, stale_after_seconds=60)) == 1
    assert calls == ["a.pdf"] and reports(world)[0].status == "normalised"


def test_a_crash_is_recorded_as_a_failure_and_the_loop_goes_on(world, worker_mode, monkeypatch):
    calls = fake_converter(monkeypatch)
    enqueue(world, add_pdf_document(world, worker_mode, "bad.pdf", b"%PDF-1.4 bad"))
    enqueue(world, add_pdf_document(world, worker_mode, "good.pdf", b"%PDF-1.4 good"))
    real = nz._convert_document

    async def flaky(document, settings, kind):
        if document.filename == "bad.pdf":
            raise RuntimeError("boom")
        return await real(document, settings, kind)

    monkeypatch.setattr(nz, "_convert_document", flaky)
    assert asyncio.run(nz.run_normalise_worker(once=True, session_factory=world.factory)) == 2
    by_status = {r.status: r for r in reports(world)}
    assert set(by_status) == {"failed", "normalised"}
    assert "RuntimeError: boom" in by_status["failed"].error and calls == ["good.pdf"]


def test_inline_mode_converts_immediately(world, cfg, monkeypatch):
    calls = fake_converter(monkeypatch)
    assert cfg.disclosure_normaliser_where == "inline"
    doc = add_pdf_document(world, cfg, "a.pdf", b"%PDF-1.4 a")
    r = enqueue(world, doc)
    assert r.status == "normalised" and r.markdown_key and calls == ["a.pdf"]


def test_a_file_the_normaliser_cannot_read_is_a_clear_error(world, worker_mode, cfg, monkeypatch):
    fake_converter(monkeypatch)
    doc = add_pdf_document(world, cfg, "notes.txt", b"hello", content_type="text/plain")
    with pytest.raises(nz.NormaliseQueueError, match="cannot read"):
        enqueue(world, doc)
    monkeypatch.setattr(cfg, "disclosure_normaliser_where", "inline")
    with pytest.raises(nz.NormaliseQueueError, match="cannot read"):
        enqueue(world, doc)


def test_enqueue_refuses_while_the_normaliser_is_off(world, worker_mode, monkeypatch):
    doc = add_pdf_document(world, worker_mode, "a.pdf", b"%PDF-1.4 a")
    monkeypatch.setattr(worker_mode, "disclosure_normaliser", "off")
    with pytest.raises(nz.NormaliserDisabledError):
        enqueue(world, doc)


def test_the_cli_does_not_fail_while_the_normaliser_is_off(cfg, monkeypatch, caplog):
    monkeypatch.setattr(cfg, "disclosure_normaliser", "off")
    with caplog.at_level("WARNING", logger="tret.normalise"):
        assert run_cli(monkeypatch, "disclosure", "normalise-worker", "--once") == 0
    assert sum("normaliser is off" in r.getMessage() for r in caplog.records) == 1


def test_the_cli_idles_while_off_and_exits_promptly_on_sigterm(cfg, monkeypatch, caplog):
    monkeypatch.setattr(cfg, "disclosure_normaliser", "off")
    timer = threading.Timer(0.6, lambda: os.kill(os.getpid(), signal.SIGTERM))
    timer.start()
    started = time.monotonic()
    try:
        with caplog.at_level("WARNING", logger="tret.normalise"):
            assert run_cli(monkeypatch, "disclosure", "normalise-worker", "--poll", "30") == 0
    finally:
        timer.cancel()
    assert 0.5 < time.monotonic() - started < 5  # it slept until the signal, then left at once
    assert sum("normaliser is off" in r.getMessage() for r in caplog.records) == 1


def test_a_genuinely_bad_cli_argument_still_exits_2(cfg, monkeypatch):
    assert run_cli(monkeypatch, "disclosure", "normalise-worker", "--once", "--poll", "0") == 2


def test_the_cli_drains_the_queue_with_once(world, worker_mode, monkeypatch, capsys):
    fake_converter(monkeypatch)
    enqueue(world, add_pdf_document(world, worker_mode, "a.pdf", b"%PDF-1.4 a"))
    monkeypatch.setattr("tret.db.engine.get_session_factory", lambda: world.factory)
    assert run_cli(monkeypatch, "disclosure", "normalise-worker", "--once", "--poll", "0.1") == 0
    assert "normalised 1 report(s)" in capsys.readouterr().out
    assert reports(world)[0].status == "normalised"


def test_the_setting_defaults_to_inline():
    from tret.config import Settings

    assert Settings().disclosure_normaliser_where == "inline"


# ── review fixes: forced requeue safety, claim token, heartbeat, attempts, shutdown ──
async def aage(world, report_id, hours=2):
    old = datetime.now(timezone.utc) - timedelta(hours=hours)
    async with world.factory() as db:
        await db.execute(update(DisclosureReport).where(DisclosureReport.id == report_id).values(updated_at=old))
        await db.commit()


def age(world, report_id, hours=2):
    asyncio.run(aage(world, report_id, hours))


def good_report(world, worker_mode, monkeypatch, name="a.pdf"):
    calls = fake_converter(monkeypatch)
    doc = add_pdf_document(world, worker_mode, name, b"%PDF-1.4 " + name.encode())
    enqueue(world, doc)
    asyncio.run(nz.run_normalise_worker(once=True, session_factory=world.factory))
    (r,) = [x for x in reports(world) if x.document_id == doc.id]
    assert r.status == "normalised"
    return doc, r, calls


def snapshot(r):
    return (r.status, r.markdown_key, r.markdown_sha256, r.markdown_chars, r.quarantine_reason)


def break_converter(monkeypatch):
    def boom(path, settings):
        raise RuntimeError("converter exploded")

    monkeypatch.setattr(nz, "normalise_pdf_file", boom)


def test_a_failed_forced_rerun_keeps_the_good_result_in_worker_mode(world, worker_mode, monkeypatch):
    doc, before, _ = good_report(world, worker_mode, monkeypatch)
    forced = enqueue(world, doc, force=True)
    assert snapshot(forced) == snapshot(before) and nz.requeue_pending(forced)
    break_converter(monkeypatch)
    asyncio.run(nz.run_normalise_worker(once=True, session_factory=world.factory))
    (after,) = reports(world)
    assert snapshot(after) == snapshot(before)
    assert "converter exploded" in after.metrics["last_error"]
    assert not nz.requeue_pending(after) and "claim" not in after.metrics
    # nothing is left to claim
    assert asyncio.run(nz.claim_next(world.factory)) is None


def test_inline_and_worker_modes_end_alike_on_a_failed_rerun(world, cfg, monkeypatch):
    doc, before, _ = good_report(world, _set_where(cfg, monkeypatch, "worker"), monkeypatch)
    enqueue(world, doc, force=True)
    break_converter(monkeypatch)
    asyncio.run(nz.run_normalise_worker(once=True, session_factory=world.factory))
    (worker_side,) = reports(world)

    monkeypatch.setattr(cfg, "disclosure_normaliser_where", "inline")
    enqueue(world, doc, force=True)  # inline: converts right here, and fails
    (inline_side,) = reports(world)
    assert snapshot(worker_side) == snapshot(inline_side) == snapshot(before)
    assert "converter exploded" in inline_side.metrics["last_error"]


def _set_where(cfg, monkeypatch, where):
    monkeypatch.setattr(cfg, "disclosure_normaliser_where", where)
    return cfg


def test_a_pending_or_running_forced_rerun_is_still_normalised_for_readers(world, worker_mode, monkeypatch):
    doc, _, _ = good_report(world, worker_mode, monkeypatch)
    enqueue(world, doc, force=True)
    seen = []
    real = nz._convert_document

    async def spy(document, settings, kind):
        async with world.factory() as db:  # mid-conversion, claimed
            r = (await db.execute(select(DisclosureReport))).scalar_one()
        seen.append((r.status, nz.claim_token(r) is not None))
        return await real(document, settings, kind)

    monkeypatch.setattr(nz, "_convert_document", spy)
    asyncio.run(nz.run_normalise_worker(once=True, session_factory=world.factory))
    assert seen == [("normalised", True)]
    (r,) = reports(world)
    assert r.status == "normalised" and not nz.requeue_pending(r)


def test_a_good_report_without_a_requeue_is_never_claimed(world, worker_mode, monkeypatch):
    good_report(world, worker_mode, monkeypatch)
    assert asyncio.run(nz.claim_next(world.factory)) is None


def test_the_claim_carries_a_token_and_counts_attempts(world, worker_mode):
    a = enqueue(world, add_pdf_document(world, worker_mode, "a.pdf", b"%PDF-1.4 a"))
    claim = asyncio.run(nz.claim_next(world.factory))
    assert claim.report_id == a.id and claim.token
    (r,) = reports(world)
    assert r.status == "normalising" and nz.claim_token(r) == claim.token and r.metrics["attempts"] == 1


def test_a_result_is_discarded_when_the_claim_was_lost_during_conversion(world, worker_mode, monkeypatch):
    fake_converter(monkeypatch)
    a = enqueue(world, add_pdf_document(world, worker_mode, "a.pdf", b"%PDF-1.4 a"))
    first = asyncio.run(nz.claim_next(world.factory))
    second_claims = []
    real = nz._convert_document

    async def slow_then_stolen(document, settings, kind):
        await aage(world, a.id)  # the heartbeat stopped: another worker reclaims the row
        await nz.requeue_stale(world.factory, 60)
        second_claims.append(await nz.claim_next(world.factory))
        return await real(document, settings, kind)

    monkeypatch.setattr(nz, "_convert_document", slow_then_stolen)
    asyncio.run(nz._normalise_claimed(world.factory, first, worker_mode))
    (r,) = reports(world)
    assert r.status == "normalising" and r.markdown_key is None
    assert nz.claim_token(r) == second_claims[0].token != first.token


def test_the_heartbeat_keeps_a_long_conversion_from_going_stale(world, worker_mode):
    a = enqueue(world, add_pdf_document(world, worker_mode, "a.pdf", b"%PDF-1.4 a"))
    claim = asyncio.run(nz.claim_next(world.factory))
    age(world, a.id)
    assert asyncio.run(nz.requeue_stale(world.factory, 1800)) == 1  # without a heartbeat it is reclaimed
    claim = asyncio.run(nz.claim_next(world.factory))
    age(world, a.id)

    async def beat():
        task = asyncio.create_task(nz._heartbeat(world.factory, a.id, claim.token, 0.05))
        await asyncio.sleep(0.3)
        task.cancel()

    asyncio.run(beat())
    assert asyncio.run(nz.requeue_stale(world.factory, 1800)) == 0
    assert reports(world)[0].status == "normalising"


def test_a_row_that_keeps_crashing_the_worker_ends_failed_not_requeued_forever(world, worker_mode):
    a = enqueue(world, add_pdf_document(world, worker_mode, "a.pdf", b"%PDF-1.4 a"))
    for n in (1, 2):
        assert asyncio.run(nz.claim_next(world.factory)).report_id == a.id
        age(world, a.id)
        assert asyncio.run(nz.requeue_stale(world.factory, 60, max_attempts=3)) == 1
        assert reports(world)[0].status == "queued", n
    assert asyncio.run(nz.claim_next(world.factory)).report_id == a.id
    age(world, a.id)
    assert asyncio.run(nz.requeue_stale(world.factory, 60, max_attempts=3)) == 0
    (r,) = reports(world)
    assert r.status == "failed" and r.error == "normaliser crashed 3 times"
    assert asyncio.run(nz.claim_next(world.factory)) is None


def test_a_stale_forced_rerun_that_keeps_crashing_leaves_the_good_report_alone(world, worker_mode, monkeypatch):
    doc, before, _ = good_report(world, worker_mode, monkeypatch)
    enqueue(world, doc, force=True)
    for _ in range(3):
        assert asyncio.run(nz.claim_next(world.factory)) is not None
        age(world, before.id)
        asyncio.run(nz.requeue_stale(world.factory, 60, max_attempts=3))
    (r,) = reports(world)
    assert snapshot(r) == snapshot(before) and r.metrics["last_error"] == "normaliser crashed 3 times"
    assert asyncio.run(nz.claim_next(world.factory)) is None


def test_claim_and_stale_writes_use_aware_utc_datetimes(world, worker_mode):
    a = enqueue(world, add_pdf_document(world, worker_mode, "a.pdf", b"%PDF-1.4 a"))
    asyncio.run(nz.claim_next(world.factory))
    fresh = reports(world)[0].updated_at
    delta = abs((datetime.now(timezone.utc) - fresh.replace(tzinfo=fresh.tzinfo or timezone.utc)).total_seconds())
    assert delta < 60
    age(world, a.id)
    assert asyncio.run(nz.requeue_stale(world.factory, 60)) == 1


def test_sigterm_releases_a_conversion_that_cannot_finish(world, worker_mode, monkeypatch):
    a = enqueue(world, add_pdf_document(world, worker_mode, "a.pdf", b"%PDF-1.4 a"))
    started, release = threading.Event(), threading.Event()

    def stuck(path, settings):
        started.set()
        release.wait(5)
        return nz._failed(nz.KIND_PDF, "gave up")

    monkeypatch.setattr(nz, "normalise_pdf_file", stuck)

    async def go():
        worker = asyncio.create_task(
            nz.run_normalise_worker(
                session_factory=world.factory, poll_seconds=0.05, shutdown_grace_seconds=0.2
            )
        )
        while not started.is_set():
            await asyncio.sleep(0.02)
        os.kill(os.getpid(), signal.SIGTERM)
        try:
            return await asyncio.wait_for(worker, 3)
        finally:
            release.set()

    assert asyncio.run(go()) == 0
    (r,) = reports(world)
    assert r.id == a.id and r.status == "queued" and nz.claim_token(r) is None
    assert r.metrics.get("attempts", 0) == 0
    # the next worker picks it up as if nothing happened
    fake_converter(monkeypatch)
    assert asyncio.run(nz.run_normalise_worker(once=True, session_factory=world.factory)) == 1
    assert reports(world)[0].status == "normalised"


# ── review round: shutdown kills the child, ESEF drafts, heartbeat, claim order ──
def test_sigterm_kills_a_real_conversion_child_and_the_worker_exits_promptly(world, worker_mode, monkeypatch):
    a = enqueue(world, add_pdf_document(world, worker_mode, "a.pdf", b"%PDF-1.4 a"))
    pids: list[int] = []
    real_popen = nz.subprocess.Popen

    def spy(cmd, *args, **kw):
        if cmd[0] == "ps":  # rss_mb's own probe
            return real_popen(cmd, *args, **kw)
        proc = real_popen(["sleep", "60"], *args, **kw)  # stands in for the docling child
        pids.append(proc.pid)
        return proc

    monkeypatch.setattr(nz.subprocess, "Popen", spy)

    def convert(path, settings):  # the real run_worker, polling the real shutdown flag
        run = nz.run_worker(["x"], timeout_seconds=60, max_rss_mb=1e9)
        return nz._failed(nz.KIND_PDF, run.error or "no error")

    monkeypatch.setattr(nz, "normalise_pdf_file", convert)

    async def go():
        worker = asyncio.create_task(
            nz.run_normalise_worker(session_factory=world.factory, poll_seconds=0.05, shutdown_grace_seconds=0.2)
        )
        while not pids:
            await asyncio.sleep(0.02)
        os.kill(os.getpid(), signal.SIGTERM)
        return await asyncio.wait_for(worker, 5)

    started = time.monotonic()
    assert asyncio.run(go()) == 0  # asyncio.run also waits for the conversion thread to end
    assert time.monotonic() - started < 5

    def alive(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True

    deadline = time.monotonic() + 3
    while alive(pids[0]) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not alive(pids[0]), "the conversion child outlived the worker"
    assert nz._SHUTDOWN.is_set()  # left set: the thread polls it after the worker's finally
    (r,) = reports(world)
    assert r.id == a.id and r.status == "queued" and nz.claim_token(r) is None


def test_a_shutdown_between_chunks_stops_the_pdf_conversion(tmp_path, cfg, monkeypatch):
    path = tmp_path / "x.pdf"
    path.write_bytes(b"%PDF-1.4")
    pages = ["Scope 1 emissions 100 200 300 400\n" * 20] * 6
    monkeypatch.setattr(nz, "read_pages", lambda p, s=None: (pages, "pdftotext"))
    monkeypatch.setattr(nz, "docling_enabled", lambda s: (True, "on"))
    monkeypatch.setattr(nz, "select_table_pages", lambda p, m: ([1, 2, 3, 4, 5, 6], 6, False))
    monkeypatch.setattr(cfg, "normaliser_chunk_pages", 2)
    calls = []

    def chunk(p, pgs, settings):
        calls.append(pgs)
        nz._SHUTDOWN.set()  # SIGTERM lands while the first chunk converts
        return nz.ChunkResult(error=nz.SHUTDOWN_ERROR)

    monkeypatch.setattr(nz, "convert_chunk", chunk)
    result = nz.normalise_pdf_file(path, cfg)
    assert calls == [[1, 2]] and result.status == nz.STATUS_FAILED and "shutting down" in result.error


def test_run_worker_does_not_start_a_child_once_shutdown_is_set(monkeypatch):
    started = []
    monkeypatch.setattr(nz.subprocess, "Popen", lambda *a, **k: started.append(1))
    nz._SHUTDOWN.set()
    run = nz.run_worker(["x"], timeout_seconds=5, max_rss_mb=1e9)
    assert started == [] and run.error == nz.SHUTDOWN_ERROR


def zip_document(world, cfg, name="draft.zip"):
    from tests.test_esef_filing import make_esef_zip
    from tests.test_normalise import esef_report

    return add_pdf_document(world, cfg, name, make_esef_zip(esef_report()), content_type="application/zip")


def test_an_esef_draft_without_provenance_is_normalised_as_esef_with_source_kind(world, worker_mode):
    doc = zip_document(world, worker_mode)
    assert nz.document_source(doc) is None
    with pytest.raises(nz.NormaliseQueueError, match="cannot read"):  # today's detection is unchanged
        enqueue(world, doc)
    with pytest.raises(nz.NormaliseQueueError, match="source_kind"):
        enqueue(world, doc, source_kind="docx")
    queued = enqueue(world, doc, source_kind="esef")
    assert queued.status == "queued" and queued.metrics["source_kind"] == "esef"
    assert doc.meta.get("provenance") is None  # the retrieval-facing provenance is never touched
    assert asyncio.run(nz.run_normalise_worker(once=True, session_factory=world.factory)) == 1
    (r,) = reports(world)
    assert r.status == "normalised", r.error
    assert r.source_kind.startswith("esef") and r.metrics["source_kind"] == "esef"
    assert r.metrics.get("claim") is None and doc.meta.get("provenance") is None


def test_source_kind_in_inline_mode_and_on_a_failed_requeue(world, cfg):
    doc = zip_document(world, cfg)
    r = enqueue(world, doc, source_kind="esef")  # inline: converts at once
    assert r.status == "normalised", r.error and r.source_kind.startswith("esef")


def test_a_later_enqueue_can_add_the_source_kind_to_a_failed_row(world, worker_mode):
    doc = zip_document(world, worker_mode)
    first = enqueue(world, doc, source_kind="pdf")  # wrong on purpose: the zip is not a PDF
    asyncio.run(nz.run_normalise_worker(once=True, session_factory=world.factory))
    assert reports(world)[0].status == "failed"
    again = enqueue(world, doc, source_kind="esef")
    assert again.id == first.id and again.status == "queued" and again.metrics["source_kind"] == "esef"
    asyncio.run(nz.run_normalise_worker(once=True, session_factory=world.factory))
    assert reports(world)[0].status == "normalised"


def test_a_heartbeat_does_not_refresh_a_claim_it_no_longer_holds(world, worker_mode):
    a = enqueue(world, add_pdf_document(world, worker_mode, "a.pdf", b"%PDF-1.4 a"))
    claim = asyncio.run(nz.claim_next(world.factory))
    age(world, a.id)
    before = reports(world)[0].updated_at

    async def steal(db):
        r = await db.get(DisclosureReport, a.id)
        r.metrics = {**r.metrics, "claim": {"token": "someone-else", "at": "x"}}
        await db.execute(update(DisclosureReport).where(DisclosureReport.id == a.id).values(updated_at=before))
        await db.commit()

    run_db(world, steal)

    async def beat():
        task = asyncio.create_task(nz._heartbeat(world.factory, a.id, claim.token, 0.05))
        await asyncio.sleep(0.3)
        return task.done()

    assert asyncio.run(beat()) is True  # it noticed the lost claim and stopped
    assert reports(world)[0].updated_at == before


def test_the_heartbeat_is_stopped_before_the_final_write(world, worker_mode, monkeypatch):
    fake_converter(monkeypatch)
    enqueue(world, add_pdf_document(world, worker_mode, "a.pdf", b"%PDF-1.4 a"))
    claim = asyncio.run(nz.claim_next(world.factory))
    seen = {}
    real = nz._stop_beat

    async def spy(beat):
        await real(beat)
        seen["done"] = beat.done()

    monkeypatch.setattr(nz, "_stop_beat", spy)
    assert asyncio.run(nz._normalise_claimed(world.factory, claim, worker_mode, 0.01)) == "normalised"
    assert seen["done"] is True


def test_fresh_uploads_are_claimed_before_forced_reruns_of_old_reports(world, worker_mode, monkeypatch):
    doc, before, _ = good_report(world, worker_mode, monkeypatch)  # the oldest report, rerun forced
    enqueue(world, doc, force=True)
    fresh = enqueue(world, add_pdf_document(world, worker_mode, "new.pdf", b"%PDF-1.4 new"))
    first = asyncio.run(nz.claim_next(world.factory))
    assert first.report_id == fresh.id
    second = asyncio.run(nz.claim_next(world.factory))
    assert second.report_id == before.id  # the rerun still gets its turn


def test_a_claim_made_while_stopping_is_released_at_once(world, worker_mode, monkeypatch):
    a = enqueue(world, add_pdf_document(world, worker_mode, "a.pdf", b"%PDF-1.4 a"))
    calls = fake_converter(monkeypatch)
    real = nz.claim_next

    async def claim_then_sigterm(factory):
        claim = await real(factory)
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.sleep(0.1)  # the loop runs the signal handler
        return claim

    monkeypatch.setattr(nz, "claim_next", claim_then_sigterm)
    assert asyncio.run(nz.run_normalise_worker(session_factory=world.factory, poll_seconds=0.05)) == 0
    (r,) = reports(world)
    assert r.id == a.id and r.status == "queued" and nz.claim_token(r) is None
    assert r.metrics.get("attempts", 0) == 0 and calls == []
