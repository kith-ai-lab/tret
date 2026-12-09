"""Chat save round 2: save any fenced block (md/csv/json/txt/html), re-saving
renames instead of failing, and a reply continued with "Continue" is previewed
and saved as the joined text. Reuses the disposable sqlite/Graph fakes of
test_learning_files."""
from __future__ import annotations

import hashlib
import types

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from tests import test_learning_files as base
from tret.api import chat_files
from tret.api.chat_preview import fenced_blocks, html_blocks, message_text
from tret.db.models import Finding
from tret.services import connections as cs
# Fixtures reused from test_learning_files (disposable sqlite + faked Graph).
env, conn, graph = base.env, base.conn, base.graph

REPLY = (
    "# Week 3 summary\n\n"
    "```md\n# Notes\n- a\n```\n\n"
    "```python\nprint(1)\n```\n\n"
    "```csv\nsite,kwh\nA,100\n```\n\n"
    "```html\n<p>deck</p>\n```\n\n"
    "```json\n{\"a\": 1}\n```\n"
)


def _wctx(env):
    return types.SimpleNamespace(id=env.ws.id)


async def _set(env, messages):
    env.conv.messages = messages
    await env.db.flush()


async def _save(env, **kw):
    kw.setdefault("filename", "x.md")
    return await chat_files.save_file(
        env.conv.id, chat_files.SaveFileBody(**kw), env.user, _wctx(env), env.db
    )


def test_fenced_blocks_index_all_languages_in_order():
    fences = fenced_blocks(REPLY)
    assert [(f.index, f.lang) for f in fences] == [(0, "md"), (1, "python"), (2, "csv"), (3, "html"), (4, "json")]
    assert html_blocks(REPLY) == ["<p>deck</p>"]  # unchanged html semantics
    assert fenced_blocks("<!doctype html><html></html>")[0].lang == "html"


async def test_fence_save_uses_language_extension_and_content(env, conn, graph):
    await _set(env, [{"role": "user", "content": "go"}, {"role": "assistant", "content": REPLY, "run_id": str(env.run.id)}])
    out = await _save(env, filename="week-3-summary.csv", message=1, fence=2)
    assert out["status"] == "uploaded" and out["filename"] == "week-3-summary-v1.csv"
    def mains():
        return [c for c in graph if not c["filename"].endswith(".audit.json")]

    assert mains()[0]["data"] == b"site,kwh\nA,100" and mains()[0]["content_type"] == "text/csv"
    # extension follows the block's language, not the client's name
    out = await _save(env, filename="notes", message=1, fence=0)
    assert out["filename"] == "notes-v1.md" and mains()[1]["content_type"] == "text/markdown"
    out = await _save(env, filename="d.md", message=1, fence=4)
    assert out["filename"] == "d.md-v1.json" and mains()[2]["content_type"] == "application/json"
    out = await _save(env, filename="deck.html", message=1, fence=3)
    assert mains()[-1]["content_type"] == "text/html" and out["filename"] == "deck-v1.html"
    # old clients: block still addresses html blocks only
    await _save(env, filename="old.html", message=1, block=0)
    assert mains()[-1]["data"] == b"<p>deck</p>"


async def test_fence_refusals(env, conn, graph):
    await _set(env, [{"role": "assistant", "content": REPLY, "run_id": str(env.run.id)}])
    for kw, code in (({"fence": 1}, 422), ({"fence": 9}, 404), ({"fence": 0, "block": 0}, 422)):
        with pytest.raises(HTTPException) as e:
            await _save(env, message=0, **kw)
        assert e.value.status_code == code
    assert graph == []


async def test_resave_renames_instead_of_failing(env, conn, graph, monkeypatch):
    await _set(env, [{"role": "assistant", "content": REPLY, "run_id": str(env.run.id)}])

    async def renaming(db, **kw):
        graph.append(kw)
        taken = sum(1 for c in graph if c["filename"] == kw["filename"]) > 1
        name = "deck 1.html" if taken else "deck.html"
        return cs.UploadResult(
            item_id="it", web_url=f"https://x/{name}", name=name, size=len(kw["data"]),
            target_slug=kw["target_slug"], path=f"Docs/Week 3/tret/{name}",
        )

    import tret.services.connections as conns

    conns.upload_connected_file = renaming  # the `graph` fixture's monkeypatch restores it
    # Versioning (cohort) normally keeps two saves from ever colliding; switch it
    # off here to exercise OneDrive's rename-on-conflict, which stays as the backstop.
    monkeypatch.setattr(chat_files, "versioned_name", lambda name, earlier: name)
    first = await _save(env, filename="deck.html", message=0, fence=3)
    # the same bytes again would be an "unchanged" save; a member edit is a real second write
    second = await _save(env, filename="deck.html", message=0, fence=3, content="<p>edited</p>")
    assert first["filename"] == "deck.html" and second["filename"] == "deck 1.html"
    assert second["requested_filename"] == "deck.html"
    deck_calls = [c for c in graph if c["filename"] == "deck.html"]
    assert deck_calls and all("conflict" not in c for c in deck_calls)  # rename default
    findings = (await env.db.execute(select(Finding))).scalars().all()
    assert {f.payload["conflict"] for f in findings} == {"rename"}


# ── continuation join ────────────────────────────────────────────────────────
CUT = "Intro\n```html\n<p>one</p>\n```\n```csv\na,b\n1,"
REST = "2\n3,4\n```\n"


def _convo():
    return [
        {"role": "user", "content": "make it"},
        {"role": "assistant", "content": CUT, "run_id": "r1", "truncated": True},
        {"role": "user", "content": "Continue exactly where you stopped.", "continuation": True},
        {"role": "assistant", "content": REST, "run_id": "r2", "continuation": True},
        {"role": "user", "content": "thanks, now another"},
        {"role": "assistant", "content": "second reply", "run_id": "r3"},
    ]


def test_message_text_joins_following_continuations_only():
    msgs = _convo()
    assert message_text(msgs, 1) == CUT + REST
    assert message_text(msgs, 5) == "second reply"  # not joined to anything
    assert message_text(msgs, 0) is None  # a user message
    assert message_text(msgs, 9) is None
    # two chained continuations, user prompts skipped
    msgs[4:4] = [
        {"role": "user", "content": "go on", "continuation": True},
        {"role": "assistant", "content": "tail", "continuation": True},
    ]
    assert message_text(msgs, 1) == CUT + REST + "tail"
    assert message_text(msgs, 5) == "tail"


async def test_save_reads_the_joined_reply(env, conn, graph):
    msgs = _convo()
    msgs[1]["run_id"] = str(env.run.id)
    await _set(env, msgs)
    # the csv fence was cut mid-block; whole once joined
    out = await _save(env, filename="t.csv", message=1, fence=1)
    assert out["status"] == "uploaded"
    assert graph[0]["data"] == b"a,b\n1,2\n3,4"  # first upload is the file itself
    f = (await env.db.execute(select(Finding))).scalars().one()
    assert f.payload["content_sha256"] == hashlib.sha256(b"a,b\n1,2\n3,4").hexdigest()
    assert f.run_id == env.run.id  # attributed to the FIRST message's run


async def test_block_starting_in_a_continuation_is_credited_to_that_run(env, conn, graph):
    from tret.db.models import Run

    run2 = Run(
        project_id=env.project.id, harness_id=env.run.harness_id, task_type="chat",
        conversation_id=env.conv.id, created_by=env.user.id, model_used="m-2", status="completed",
    )
    env.db.add(run2)
    await env.db.flush()
    first = "Intro\n```html\n<p>one</p>\n```\n"
    second = "```csv\na,b\n1,2\n```\n"
    msgs = [
        {"role": "user", "content": "make it"},
        {"role": "assistant", "content": first, "run_id": str(env.run.id), "truncated": True},
        {"role": "user", "content": "Continue", "continuation": True},
        {"role": "assistant", "content": second, "run_id": str(run2.id), "continuation": True},
    ]
    await _set(env, msgs)
    await _save(env, filename="t.csv", message=1, fence=1)  # starts in the second part
    await _save(env, filename="one.html", message=1, block=0)  # starts in the first
    f_csv, f_html = (await env.db.execute(select(Finding).order_by(Finding.created_at))).scalars().all()
    assert f_csv.run_id == run2.id and f_csv.provenance["model"] == "m-2"
    assert f_html.run_id == env.run.id and f_html.provenance["model"] == "m-1"


def test_with_extension_treats_equivalent_extensions_as_the_same():
    w = chat_files._with_extension
    assert w("x.htm", "html") == "x.htm"
    assert w("X.HTML", "html") == "X.HTML"
    assert w("x.markdown", "md") == "x.markdown"
    assert w("x.text", "txt") == "x.text"
    assert w("x", "html") == "x.html"
    assert w("x.md", "json") == "x.md.json"


def test_with_extension_trims_the_stem_to_stay_within_the_limit():
    out = chat_files._with_extension("a" * 200, "json")
    assert out.endswith(".json") and len(out) == 200
    assert cs.safe_upload_path(out) == out
    out = chat_files._with_extension("dir/" + "b" * 200, "html")
    assert out.endswith(".html") and cs.safe_upload_path(out) == out
