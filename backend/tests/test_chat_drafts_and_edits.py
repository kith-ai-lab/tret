"""Drafted files are visible under the reply, never silently replaced, can be saved
(by hand or by autosave), and a member's edit is saved as the next version and
labelled as theirs. Reuses the disposable sqlite/Graph fakes of test_learning_files."""
from __future__ import annotations

import asyncio
import hashlib
import json
import types
import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from tests import test_learning_files as base
from tret.api import chat, chat_files, documents
from tret.config import get_settings
from tret.db.models import Document, Finding, Run, WorkspaceMember
from tret.engine import context as context_module
from tret.engine import tools as tools_module
from tret.storage import document_key, get_store

env, conn, graph = base.env, base.conn, base.graph


class _NoEngine:
    async def execute(self, run_id):
        return None


@pytest.fixture(autouse=True)
def _engine(monkeypatch):
    monkeypatch.setattr(chat, "get_harness_engine", lambda: _NoEngine())


@pytest.fixture(autouse=True)
async def _approver(env):
    await env.db.rollback()
    env.db.add(WorkspaceMember(user_id=env.user.id, workspace_id=env.ws.id, role="approver"))
    await env.db.commit()


def _wctx(env):
    return types.SimpleNamespace(id=env.ws.id, workspace=env.ws, role="approver")


def _mains(graph):
    return [c["filename"] for c in graph if not c["filename"].endswith(".audit.json")]


def _uploads(graph):
    return [c for c in graph if not c["filename"].endswith(".audit.json")]


def _ctx(env, run_id=None):
    ctx = base._ctx(env, session_folders=base.FOLDERS)
    if run_id is not None:
        ctx.run_id = run_id
    return ctx


async def _draft(env, name, text, mode="create", run_id=None):
    out = await tools_module.draft_file(_ctx(env, run_id), name, text, mode)
    await env.db.flush()
    return out


async def _docs(env, name=None):
    rows = (await env.db.execute(select(Document).where(Document.source_kind == "generated"))).scalars().all()
    rows = [d for d in rows if name is None or d.filename == name]
    return sorted(rows, key=lambda d: d.meta["draft_version"])


async def _raw_draft(env, name, data: bytes):
    sha = hashlib.sha256(data).hexdigest()
    store = get_store(get_settings())
    key = document_key(sha, name)
    await store.put(key, data)
    doc = Document(
        project_id=env.project.id, filename=name, content_type="application/octet-stream",
        byte_size=len(data), storage_path=str(await store.local_path(key)), storage_key=key,
        extraction_status="done", sha256=sha, source_kind="generated",
        meta={"scope": str(env.conv.id), "run_id": str(env.run.id), "draft_version": 1},
    )
    env.db.add(doc)
    await env.db.flush()
    return doc


async def _set_messages(env, *msgs):
    env.conv.messages = list(msgs)
    await env.db.flush()


def _assistant(content="Here you go.", run_id=None):
    return {"role": "assistant", "content": content, "run_id": str(run_id or "")}


# ── draft_file ───────────────────────────────────────────────────────────────
async def test_create_twice_keeps_both_and_append_goes_to_the_newest(env):
    await _draft(env, "r.md", "one")
    out = await _draft(env, "r.md", "two")
    assert "draft 2" in out and "kept" in out
    v1, v2 = await _docs(env, "r.md")
    assert v1.meta["superseded_by"] == str(v2.id) and not v2.meta.get("superseded_by")
    assert (v1.meta["draft_version"], v2.meta["draft_version"]) == (1, 2)
    await _draft(env, "r.md", "-more", "append")
    v1, v2 = await _docs(env, "r.md")
    assert (v1.byte_size, v2.byte_size) == (3, 8)
    assert await _read(v1) == b"one" and await _read(v2) == b"two-more"
    await _draft(env, "r.md", "third")
    assert len(await _docs(env, "r.md")) == 3


async def _read(doc):
    from tret.storage import document_bytes

    return await document_bytes(doc, get_settings())


async def test_every_write_sets_the_run_that_touched_it(env):
    await _draft(env, "r.md", "one")
    other = uuid.uuid4()
    await _draft(env, "r.md", "+", "append", run_id=other)
    (d,) = await _docs(env, "r.md")
    assert d.meta["run_id"] == str(other)


# ── GET /api/documents/{id}/content ──────────────────────────────────────────
async def test_content_route_serves_text_with_locked_down_headers(env):
    await _draft(env, "deck.html", "<script>alert(1)</script>")
    (d,) = await _docs(env)
    r = await documents.get_document_content(d.id, env.user, _wctx(env), env.db)
    assert r.body == b"<script>alert(1)</script>"
    assert r.headers["content-type"].startswith("text/plain")  # never HTML as HTML
    assert r.headers["content-disposition"] == "attachment; filename*=UTF-8''deck.html"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["content-security-policy"] == "sandbox; default-src 'none'"
    await _draft(env, "notes.md", "hi")
    md = next(x for x in await _docs(env) if x.filename == "notes.md")
    r = await documents.get_document_content(md.id, env.user, _wctx(env), env.db)
    assert r.headers["content-type"].startswith("text/markdown")
    assert r.headers["x-content-type-options"] == "nosniff"


async def test_content_route_is_workspace_scoped_and_generated_only(env):
    await _draft(env, "a.md", "x")
    (d,) = await _docs(env)
    with pytest.raises(HTTPException) as e:
        await documents.get_document_content(d.id, env.user, types.SimpleNamespace(id=uuid.uuid4()), env.db)
    assert e.value.status_code == 404
    upload = await base._stored_doc(env, "up.txt", b"secret")
    upload.source_kind = "upload"
    await env.db.flush()
    with pytest.raises(HTTPException) as e:
        await documents.get_document_content(upload.id, env.user, _wctx(env), env.db)
    assert e.value.status_code == 404


# ── drafted_files on messages ────────────────────────────────────────────────
async def test_enrich_attaches_drafted_files_to_the_run_that_wrote_them(env):
    r2 = Run(
        project_id=env.project.id, harness_id=uuid.uuid4(), task_type="chat",
        conversation_id=env.conv.id, created_by=env.user.id, status="completed",
    )
    env.db.add(r2)
    await env.db.flush()
    await _draft(env, "b.md", "bb")
    await _draft(env, "a.md", "a1")
    await _draft(env, "a.md", "a2")  # v2; v1 stays, superseded
    await _set_messages(
        env, {"role": "user", "content": "go"}, _assistant(run_id=env.run.id),
        {"role": "user", "content": "more"}, _assistant(run_id=r2.id),
    )
    msgs = await chat._enrich_messages(env.db, env.conv)
    items = msgs[1]["drafted_files"]
    assert [(i["filename"], i["draft_version"], i["superseded"]) for i in items] == [
        ("a.md", 1, True), ("a.md", 2, False), ("b.md", 1, False),
    ]
    assert set(items[0]) == {
        "document_id", "filename", "byte_size", "content_type", "draft_version", "superseded", "updated_at",
    }
    assert items[2]["byte_size"] == 2
    assert msgs[3]["drafted_files"] == [] and msgs[0].get("drafted_files") is None
    # a later reply that appends to a draft takes it over
    await _draft(env, "b.md", "+", "append", run_id=r2.id)
    msgs = await chat._enrich_messages(env.db, env.conv)
    assert [i["filename"] for i in msgs[3]["drafted_files"]] == ["b.md"]
    assert [i["filename"] for i in msgs[1]["drafted_files"]] == ["a.md", "a.md"]


# ── saving a drafted file ────────────────────────────────────────────────────
async def _save(env, **kw):
    kw.setdefault("filename", "plan")
    return await chat_files.save_file(env.conv.id, chat_files.SaveFileBody(**kw), env.user, _wctx(env), env.db)


async def test_save_a_drafted_file(env, conn, graph):
    await _draft(env, "plan.md", "# Plan\nbody")
    (d,) = await _docs(env)
    await _set_messages(env, {"role": "user", "content": "go"}, _assistant(run_id=env.run.id))
    out = await _save(env, message=1, document_id=d.id)
    assert out["status"] == "uploaded" and out["filename"] == "plan-v1.md"
    assert graph[0]["data"] == b"# Plan\nbody"
    f = (await env.db.execute(select(Finding))).scalars().one()
    assert f.run_id == env.run.id and f.payload["document_id"] == str(d.id)
    assert f.payload["message"] == 1 and f.payload["fence"] is None and not f.payload.get("edited_by_member")
    entry = chat._saved_file(f)
    assert entry["document_id"] == str(d.id) and entry["edited"] is False


async def test_save_a_drafted_file_refusals(env, conn, graph):
    await _draft(env, "plan.md", "x")
    (d,) = await _docs(env)
    await _set_messages(env, {"role": "user", "content": "go"}, _assistant("```md\n# a\n```", run_id=env.run.id))
    for extra in ({"fence": 0}, {"block": 0}):
        with pytest.raises(HTTPException) as e:
            await _save(env, message=1, document_id=d.id, **extra)
        assert e.value.status_code == 422
    with pytest.raises(HTTPException) as e:  # message 0 is the member's
        await _save(env, message=0, document_id=d.id)
    assert e.value.status_code == 404
    with pytest.raises(HTTPException) as e:
        await _save(env, message=9, document_id=d.id)
    assert e.value.status_code == 404
    with pytest.raises(HTTPException) as e:  # unknown id
        await _save(env, message=1, document_id=uuid.uuid4())
    assert e.value.status_code == 404
    up = await base._stored_doc(env, "up.md", b"x")  # not generated
    with pytest.raises(HTTPException) as e:
        await _save(env, message=1, document_id=up.id)
    assert e.value.status_code == 404
    d.meta = {**d.meta, "scope": str(uuid.uuid4())}  # another conversation's draft
    await env.db.flush()
    with pytest.raises(HTTPException) as e:
        await _save(env, message=1, document_id=d.id)
    assert e.value.status_code == 404
    binary = await _raw_draft(env, "bin.md", b"\xff\xfe\x00")
    with pytest.raises(HTTPException) as e:
        await _save(env, message=1, document_id=binary.id)
    assert e.value.status_code == 422 and "not a text file" in e.value.detail
    orphan = await _raw_draft(env, "orphan.md", b"hello")
    orphan.meta = {**orphan.meta, "run_id": str(uuid.uuid4())}
    await env.db.flush()
    with pytest.raises(HTTPException) as e:
        await _save(env, message=1, document_id=orphan.id)
    assert e.value.status_code == 409 and e.value.detail["code"] == "no_run"
    big = await _raw_draft(env, "big.md", b"a" * (chat_files.MAX_CONNECTED_WRITE_CONTENT_BYTES + 1))
    with pytest.raises(HTTPException) as e:
        await _save(env, message=1, document_id=big.id)
    assert e.value.status_code == 413
    assert graph == []


# ── member edits ─────────────────────────────────────────────────────────────
REPLY = "# Week\n\n```md\n# Notes\n- model text\n```\n"


async def test_edit_of_a_fence_is_the_next_version_and_labelled(env, conn, graph):
    await _set_messages(env, {"role": "user", "content": "go"}, _assistant(REPLY, run_id=env.run.id))
    first = await _save(env, filename="notes.md", message=1, fence=0)
    assert first["filename"] == "notes-v1.md"
    out = await _save(env, filename="notes.md", message=1, fence=0, content="# Notes\n- the member's words")
    assert out["status"] == "uploaded" and out["filename"] == "notes-v2.md"
    assert _uploads(graph)[1]["data"] == b"# Notes\n- the member's words"
    f = await env.db.get(Finding, uuid.UUID(out["finding_id"]))
    assert f.payload["edited_by_member"] is True
    assert f.payload["edited_from"] == {"message": 1, "fence": 0}
    assert f.provenance["via"] == "member edit, POST /api/chat/{id}/files"
    assert f.provenance["edited_by_user"] == str(env.user.id)
    assert f.payload["content_sha256"] == hashlib.sha256(b"# Notes\n- the member's words").hexdigest()
    assert f.run_id == env.run.id
    assert chat._saved_file(f)["edited"] is True


async def test_edit_of_a_drafted_file_is_versioned_even_the_first_time(env, conn, graph):
    await _draft(env, "plan.md", "model")
    (d,) = await _docs(env)
    await _set_messages(env, {"role": "user", "content": "go"}, _assistant(run_id=env.run.id))
    out = await _save(env, filename="plan.md", message=1, document_id=d.id, content="member")
    assert out["filename"] == "plan-v1.md" and _uploads(graph)[0]["data"] == b"member"
    f = await env.db.get(Finding, uuid.UUID(out["finding_id"]))
    assert f.payload["edited_from"] == {"document_id": str(d.id)} and f.payload["document_id"] == str(d.id)


async def test_edit_needs_exactly_one_addressed_deliverable(env, conn, graph):
    await _draft(env, "plan.md", "model")
    (d,) = await _docs(env)
    await _set_messages(env, {"role": "user", "content": "go"}, _assistant(REPLY, run_id=env.run.id))
    for kw in (
        {},  # nothing addressed: no whole-message edit
        {"block": 0},
        {"fence": 0, "document_id": d.id},
    ):
        with pytest.raises(HTTPException) as e:
            await _save(env, message=1, content="x", **kw)
        assert e.value.status_code == 422
    with pytest.raises(HTTPException) as e:  # the fence must exist, like a normal save
        await _save(env, message=1, fence=5, content="x")
    assert e.value.status_code == 404
    with pytest.raises(HTTPException) as e:  # empty edit
        await _save(env, message=1, fence=0, content="")
    assert e.value.status_code == 422
    assert graph == []


def test_edit_route_still_requires_the_approver_role():
    import inspect

    from tret.api.workspace import require_workspace_approver

    dep = inspect.signature(chat_files.save_file).parameters["ctx"].default
    assert dep.dependency is require_workspace_approver


async def test_an_analyst_cannot_edit_and_save(env):
    from tret.api.workspace import require_workspace_approver

    member = await env.db.get(WorkspaceMember, (env.user.id, env.ws.id))
    member.role = "analyst"
    await env.db.flush()
    with pytest.raises(HTTPException) as e:
        await require_workspace_approver(
            await _real_ctx(env)
        )
    assert e.value.status_code == 403


async def _real_ctx(env):
    from tret.api.workspace import WorkspaceContext
    import inspect

    fields = inspect.signature(WorkspaceContext).parameters
    return WorkspaceContext(**{k: v for k, v in {"id": env.ws.id, "workspace": env.ws, "role": "analyst"}.items() if k in fields})


# ── autosave of drafted files ────────────────────────────────────────────────
async def _turn(env, reply, drafts=(), tool_proposed=()):
    run = Run(
        project_id=env.project.id, harness_id=uuid.uuid4(), task_type="chat",
        conversation_id=env.conv.id, created_by=env.user.id, model_used="m-1",
        status="completed", task_input={}, messages=[{"role": "assistant", "content": reply}],
    )
    env.db.add(run)
    await env.db.commit()
    for name, text, mode in drafts:
        await _draft(env, name, text, mode, run_id=run.id)
    await env.db.commit()
    for name in tool_proposed:
        d = next(x for x in await _docs(env, name) if not x.meta.get("superseded_by"))
        await tools_module.propose_connected_write(_ctx(env, run.id), target="session-1", document_id=str(d.id))
        await env.db.commit()
    await chat._execute_and_record(run.id, env.conv.id)
    while chat._background_tasks:
        await asyncio.gather(*list(chat._background_tasks))
    await env.db.refresh(env.conv)
    return run


async def _findings(env):
    await env.db.rollback()
    return (await env.db.execute(select(Finding).order_by(Finding.created_at))).scalars().all()


async def test_autosave_saves_the_newest_version_of_each_drafted_file(env, conn, graph):
    conv_id = env.conv.id
    await _turn(env, "Done, see the files.", drafts=[
        ("report.html", "<p>old</p>", "create"), ("report.html", "<p>new</p>", "create"),
        ("report.html", "<p>!</p>", "append"), ("data.csv", "a,b", "create"),
    ])
    assert sorted(_mains(graph)) == ["data-v1.csv", "report-v1.html"]
    by_name = {c["filename"]: c["data"] for c in graph}
    assert by_name["report-v1.html"] == b"<p>new</p><p>!</p>"
    fs = await _findings(env)
    assert all(f.payload["auto"] and f.payload["fence"] is None and f.payload["message"] == 0 for f in fs)
    assert {f.payload["document_id"] for f in fs} == {
        str(d.id) for d in await _docs(env) if not d.meta.get("superseded_by")
    }
    # the same reply autosaved again does not save the same bytes twice
    n = len(graph)
    await chat_files.autosave_reply(conv_id, 0)
    assert len(graph) == n


async def test_autosave_skips_drafts_already_proposed_by_the_model(env, conn, graph):
    await _turn(env, "Done.", drafts=[("a.md", "# A", "create"), ("b.md", "# B", "create")], tool_proposed=["a.md"])
    assert _mains(graph) == ["b-v1.md"]


async def test_autosave_ignores_drafts_of_other_replies_and_non_text(env, conn, graph):
    await _raw_draft(env, "bin.md", b"\xff\xfe\x00")  # not text: never autosaved
    await _turn(env, "Nothing new here.")
    assert graph == []
    await _turn(env, "Now one.", drafts=[("x.md", "# X", "create")])
    assert _mains(graph) == ["x-v1.md"]
    await _turn(env, "A later reply without drafts.")  # x.md belongs to the earlier reply
    assert _mains(graph) == ["x-v1.md"]


async def test_autosave_survives_a_draft_whose_bytes_cannot_be_read(env, conn, graph, monkeypatch):
    real = chat_files.document_bytes

    async def flaky(doc, settings):
        if doc.filename == "bad.md":
            raise RuntimeError("storage down")
        return await real(doc, settings)

    monkeypatch.setattr(chat_files, "document_bytes", flaky)
    reply = "Here.\n\n```md\n# Fenced\n- x\n```"
    await _turn(env, reply, drafts=[("bad.md", "# Bad", "create"), ("good.md", "# Good", "create")])
    names = _mains(graph)
    assert "good-v1.md" in names and "bad-v1.md" not in names
    assert "fenced-v1.md" in names  # the fenced block was saved too


async def test_autosave_cap_is_shared_by_blocks_and_drafts(env, conn, graph):
    reply = "\n\n".join(f"```md\n# Block {i}\n- x\n```" for i in range(8))
    await _turn(env, reply, drafts=[(f"d{i}.md", f"# D {i}", "create") for i in range(4)])
    assert len(_mains(graph)) == chat_files.MAX_AUTOSAVE_BLOCKS
    assert sum(1 for n in _mains(graph) if n.startswith("block-")) == 8  # blocks come first


# ── the model is told about member edits ─────────────────────────────────────
def test_member_edits_block_text():
    assert context_module.member_edits_block([]) is None
    edits = [(f"Docs/Week 3/tret/f{i}-v2.md", "plan.md" if i else "") for i in range(12)]
    b = context_module.member_edits_block(edits)
    assert b.text.startswith("## Files the member edited")
    assert "- Docs/Week 3/tret/f0-v2.md (edited from a drafted file)" in b.text
    assert "- Docs/Week 3/tret/f1-v2.md (edited from plan.md)" in b.text
    assert "f9-v2.md" in b.text and "f10-v2.md" not in b.text  # at most ten
    assert "start from the member's version" in b.text and "read_connected_file" in b.text


async def test_member_edits_lookup_reads_uploaded_edited_chat_saves_only(env, conn, graph):
    from tret.engine.harness import _member_edits

    await _set_messages(env, {"role": "user", "content": "go"}, _assistant(REPLY, run_id=env.run.id))
    assert await _member_edits(env.db, env.conv.id) == []
    await _save(env, filename="notes.md", message=1, fence=0)  # a plain save: not an edit
    assert await _member_edits(env.db, env.conv.id) == []
    out = await _save(env, filename="notes.md", message=1, fence=0, content="mine")
    got = await _member_edits(env.db, env.conv.id)
    assert len(got) == 1 and got[0][0].endswith("notes-v2.md") and out["status"] == "uploaded"


async def test_audit_of_an_edit_is_not_a_model_certificate_but_a_plain_save_is_unchanged(env, conn, graph):
    await _set_messages(env, {"role": "user", "content": "go"}, _assistant(REPLY, run_id=env.run.id))
    await _save(env, filename="notes.md", message=1, fence=0)
    await _save(env, filename="notes.md", message=1, fence=0, content="# Notes\n- the member's words")
    audits = [json.loads(c["data"]) for c in graph if c["filename"].endswith(".audit.json")]
    assert len(audits) == 2
    plain, edit = audits
    assert "edited_by_member" not in plain and "grounding_note" not in plain
    assert edit["edited_by_member"]["edited_by"]["user_id"] == str(env.user.id)
    assert edit["edited_by_member"]["edited_from"] == {"message": 1, "fence": 0}
    assert "member's, not the model's" in edit["edited_by_member"]["note"]
    assert edit["grounding"] is None and "Not checked" in edit["grounding_note"]
    assert "original_run_note" in edit and edit["file"]["name"] == "notes-v2.md"


# ── cohort prompt ────────────────────────────────────────────────────────────
def test_cohort_guidance_builds_long_files_in_parts_with_helpers_gathering_facts():
    g = context_module.COHORT_GUIDANCE
    assert "draft_file" in g and "delegate_parallel" in g
    assert "1,500 words" in g and "nothing is overwritten" in g
    assert "read_connected_file" in g and "propose_connected_write" not in g
    assert context_module.COHORT_GUIDANCE_NO_ANALYSIS != g  # the Numbers replace still matches
    assert "run_analysis" not in context_module.COHORT_GUIDANCE_NO_ANALYSIS
    assert "Decks and brand." in g and "Illustrative figures." in g


def test_cohort_guidance_limits_helpers_and_rechecks_earlier_turns():
    # Ben 2026-12-10: a $0.88 helper on a short prompt; a long session that
    # repeated findings its earlier turns never retrieved (chat history carries
    # earlier replies but not their tool results).
    g = context_module.COHORT_GUIDANCE
    assert "Helpers cost the member money." in g and "at least three independent parts" in g
    assert "Earlier turns." in g and "read the file or page again in this turn" in g
    assert "Earlier turns." in context_module.COHORT_GUIDANCE_NO_ANALYSIS
