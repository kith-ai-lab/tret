"""A save of the same bytes as the file's latest save writes nothing: it answers with
the existing save, flagged `unchanged`. Only the LATEST version counts (A, B, A is v3);
a failed or rejected earlier save never blocks a retry."""
from __future__ import annotations

from sqlalchemy import select

from tests.test_chat_drafts_and_edits import (  # noqa: F401 - autouse fixtures must be in this module
    _approver,
    _assistant,
    _ctx,
    _docs,
    _draft,
    _engine,
    _mains,
    _save,
    _set_messages,
    _turn,
    _wctx,
    base,
)
from tests import test_workspace_collection_harness as _harness
from tret.api import chat_files
from tret.db.models import Finding

env, conn, graph, db = base.env, base.conn, base.graph, _harness.db


async def _first_draft(env):
    await _draft(env, "plan.md", "# Plan\nbody")
    (d,) = await _docs(env)
    await _set_messages(env, {"role": "user", "content": "go"}, _assistant(run_id=env.run.id))
    return d


async def test_a_manual_save_after_an_identical_autosave_writes_nothing(env, conn, graph):
    await _turn(env, "Done.", drafts=[("plan.md", "# Plan\nbody", "create")])
    assert _mains(graph) == ["plan-v1.md"]
    (d,) = await _docs(env)
    before = len((await env.db.execute(select(Finding))).scalars().all())
    out = await _save(env, message=0, document_id=d.id)
    assert out["unchanged"] is True and out["status"] == "uploaded"
    assert out["filename"] == "plan-v1.md" and out["path"].endswith("plan-v1.md")
    assert _mains(graph) == ["plan-v1.md"]  # nothing was uploaded
    assert len((await env.db.execute(select(Finding))).scalars().all()) == before  # and no finding written


async def test_a_second_manual_save_of_the_same_file_is_unchanged(env, conn, graph):
    d = await _first_draft(env)
    first = await _save(env, message=1, document_id=d.id)
    assert first["unchanged"] is False and first["filename"] == "plan-v1.md"
    again = await _save(env, message=1, document_id=d.id)
    assert again["unchanged"] is True and again["finding_id"] == first["finding_id"]
    assert _mains(graph) == ["plan-v1.md"]


async def test_changed_content_is_the_next_version(env, conn, graph):
    d = await _first_draft(env)
    await _save(env, message=1, document_id=d.id)
    edited = await _save(env, message=1, document_id=d.id, content="# Plan\nbody changed")
    assert edited["unchanged"] is False and edited["filename"] == "plan-v2.md"
    assert _mains(graph) == ["plan-v1.md", "plan-v2.md"]


async def test_only_the_latest_version_is_compared(env, conn, graph):
    d = await _first_draft(env)
    assert (await _save(env, message=1, document_id=d.id))["filename"] == "plan-v1.md"  # A
    assert (await _save(env, message=1, document_id=d.id, content="# B"))["filename"] == "plan-v2.md"  # B
    third = await _save(env, message=1, document_id=d.id)  # A again: not the latest, so a real v3
    assert third["unchanged"] is False and third["filename"] == "plan-v3.md"
    assert _mains(graph) == ["plan-v1.md", "plan-v2.md", "plan-v3.md"]
    assert (await _save(env, message=1, document_id=d.id))["unchanged"] is True  # now A is the latest


async def test_a_fenced_block_saved_twice_is_unchanged_too(env, conn, graph):
    await _set_messages(
        env, {"role": "user", "content": "go"}, _assistant("# Plan\n\n```md\n# Plan\nbody\n```", run_id=env.run.id)
    )
    first = await _save(env, message=1, fence=0)
    again = await _save(env, message=1, fence=0)
    assert first["unchanged"] is False and again["unchanged"] is True
    assert _mains(graph) == ["plan-v1.md"]


async def test_a_failed_earlier_save_does_not_block_a_retry(env, conn, graph):
    d = await _first_draft(env)
    first = await _save(env, message=1, document_id=d.id)
    finding = (await env.db.execute(select(Finding))).scalars().one()
    finding.payload = {**finding.payload, "upload": {"status": "failed", "error": "boom"}}
    await env.db.flush()
    retry = await _save(env, message=1, document_id=d.id)
    assert retry["unchanged"] is False and retry["finding_id"] != first["finding_id"]
    assert retry["filename"] == "plan-v1.md"  # a failed save took no version


async def test_a_rejected_earlier_save_does_not_block_a_retry(env, conn, graph):
    d = await _first_draft(env)
    await _save(env, message=1, document_id=d.id)
    finding = (await env.db.execute(select(Finding))).scalars().one()
    finding.status = "rejected"
    await env.db.flush()
    assert (await _save(env, message=1, document_id=d.id))["unchanged"] is False


async def test_a_save_still_in_progress_counts_as_saved(env, conn, graph):
    d = await _first_draft(env)
    await _save(env, message=1, document_id=d.id)
    finding = (await env.db.execute(select(Finding))).scalars().one()
    finding.payload = {**finding.payload, "upload": None}  # not uploaded yet
    await env.db.flush()
    again = await _save(env, message=1, document_id=d.id)
    assert again["unchanged"] is True and again["status"] == "pending"
    assert _mains(graph) == ["plan-v1.md"]


async def test_a_pending_save_that_then_fails_does_not_block_the_next_manual_save(env, conn, graph):
    d = await _first_draft(env)
    await _save(env, message=1, document_id=d.id)
    finding = (await env.db.execute(select(Finding))).scalars().one()
    finding.payload = {**finding.payload, "upload": None}  # still uploading
    await env.db.flush()
    pending = await _save(env, message=1, document_id=d.id)
    assert pending["unchanged"] is True and pending["status"] == "pending"
    # The earlier upload then fails: a failed save is not a save, so the next click writes normally.
    finding.payload = {**finding.payload, "upload": {"status": "failed", "error": "boom"}}
    await env.db.flush()
    retry = await _save(env, message=1, document_id=d.id)
    assert retry["unchanged"] is False and retry["status"] == "uploaded"
    assert retry["finding_id"] != pending["finding_id"]
    assert retry["filename"] == "plan-v1.md"  # the failed save took no version
    assert _mains(graph)[-1] == "plan-v1.md"


async def test_autosave_of_the_same_reply_after_a_manual_save_writes_nothing(env, conn, graph):
    conv_id = env.conv.id
    await _turn(env, "Done.", drafts=[("plan.md", "# Plan\nbody", "create")])
    (d,) = await _docs(env)
    await _save(env, message=0, document_id=d.id)
    n = len(graph)
    await chat_files.autosave_reply(conv_id, 0)
    assert len(graph) == n


async def test_same_bytes_to_another_folder_is_a_new_save(env, conn, graph):
    d = await _first_draft(env)
    env.conv.connected_folders = [
        *env.conv.connected_folders,
        {"drive_id": "d2", "item_id": "i2", "name": "Elsewhere", "path": "Docs/Elsewhere", "web_url": "u2"},
    ]
    await env.db.flush()
    resolved, _ = await chat_files._targets_for(env.db, env.ws.id, env.conv)
    slugs = [t.slug for t, _k in resolved]
    assert len(slugs) >= 2, slugs
    first = await _save(env, message=1, document_id=d.id, target_slug=slugs[0])
    same = await _save(env, message=1, document_id=d.id, target_slug=slugs[0])
    assert same["unchanged"] is True and same["finding_id"] == first["finding_id"]
    other = await _save(env, message=1, document_id=d.id, target_slug=slugs[1])
    assert other["unchanged"] is False and other["finding_id"] != first["finding_id"]
    assert len(_mains(graph)) == 2


async def test_an_old_in_progress_save_does_not_block_a_retry(env, conn, graph):
    from datetime import timedelta

    from tret.db.models import utcnow

    d = await _first_draft(env)
    first = await _save(env, message=1, document_id=d.id)
    finding = (await env.db.execute(select(Finding))).scalars().one()
    finding.payload = {**finding.payload, "upload": None}
    finding.created_at = utcnow() - timedelta(seconds=chat_files.SAVE_IN_PROGRESS_SECONDS - 30)
    await env.db.flush()
    assert (await _save(env, message=1, document_id=d.id))["unchanged"] is True  # recent: still in progress
    finding.created_at = utcnow() - timedelta(seconds=chat_files.SAVE_IN_PROGRESS_SECONDS + 30)
    await env.db.flush()
    retry = await _save(env, message=1, document_id=d.id)  # stale: ignored, written normally
    assert retry["unchanged"] is False and retry["finding_id"] != first["finding_id"]
