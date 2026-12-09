"""Tool results of earlier turns of a chat conversation, for the number check.

A figure the agent read from a source (an uploaded document, a fetched page, a
connected file) in one turn is still a figure from a source in the next turn, but
the next turn's run only carries the earlier turns' user/assistant text
(`task_input["_history"]`, lean on purpose). Each earlier turn's run keeps its
whole transcript, tool results included, on `runs.messages`, so this module reads
those back, under the same conversation and workspace as the run being checked,
and hands them to `grounding.evidence_numbers` as `earlier_results`. Nothing is
re-fetched or re-read: what is stored is what is used (a result the transcript
stored truncated counts as truncated).

The rules stay `grounding.py`'s; this module only decides what is loaded and which
reads are excluded NOW:

* only `role == "tool"` messages; never assistant text, never call arguments
  (those are kept only so the result's echoed numbers can be subtracted);
* a read of a file Tret wrote (`tools.doc_written_by_tret`, the same test the read
  tools use when they mark a result `GENERATED_MARKER`) is excluded, judged on the
  file's state today: a file the member has since accepted as a source counts, one
  no longer accepted does not. A read whose document cannot be resolved (deleted,
  other workspace) keeps whatever the marker said when it was written;
* never a delegation tool's result (`grounding.DELEGATION_TOOLS`): another model
  run's prose is not a source, and the parent's own check of THAT turn is the only
  thing that vetted it;
* a run that is itself a delegated child gets nothing (its own transcript is its
  whole conversation; the parent's transcript is not its evidence);
* an earlier read of a file that was marked `GENERATED_MARKER` when it was read
  and has since been accepted counts only if it read the version that was
  accepted (`accepted_as_input["sha256"]`); an acceptance that recorded no version
  backs no earlier read (the model can read the file again);
* newest first, at most `MAX_EARLIER_TURNS` runs and `MAX_EARLIER_CHARS` of result
  text (one result is cut at `MAX_RESULT_CHARS`), returned oldest first so a
  `calculate` is re-checked in order.
"""
from __future__ import annotations

import uuid
from types import SimpleNamespace

from sqlalchemy import select

from tret.db.models import Document, Finding, Project, Run
from tret.engine.grounding import (
    DELEGATION_TOOLS,
    DOCUMENT_META_KEY,
    GENERATED_MARKER,
    REREAD_TOOLS,
    EarlierResult,
    EarlierResults,
)
from tret.engine.tools import doc_written_by_tret

MAX_EARLIER_TURNS = 20
MAX_EARLIER_CHARS = 1_000_000
MAX_RESULT_CHARS = 200_000
READ_TOOLS = REREAD_TOOLS


def _read_document_id(name: str, arguments: dict, meta: dict) -> uuid.UUID | None:
    """The document a read tool read: the id the engine put on the result's meta when
    it ran, else (`read_document` only) the id the call asked for."""
    raw = meta.get(DOCUMENT_META_KEY)
    if not isinstance(raw, str) and name == "read_document":
        raw = arguments.get("document_id")
    if not isinstance(raw, str):
        return None
    try:
        return uuid.UUID(raw)
    except ValueError:
        return None


def _turn_results(messages: object) -> list[tuple[str, dict, str, dict]]:
    """`(tool name, arguments, result text, meta)` of every stored tool result of one
    run, in order, except a delegation tool's. Tolerates a malformed transcript
    (skips what it cannot read)."""
    if not isinstance(messages, list):
        return []
    calls: dict[str, tuple[str, dict]] = {}
    out: list[tuple[str, dict, str, dict]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        if msg.get("role") == "assistant":
            for call in msg.get("tool_calls") or []:
                if isinstance(call, dict) and call.get("id"):
                    args = call.get("arguments")
                    calls[str(call["id"])] = (str(call.get("name") or ""), args if isinstance(args, dict) else {})
        elif msg.get("role") == "tool":
            name, args = calls.get(str(msg.get("tool_call_id") or ""), ("", {}))
            if name in DELEGATION_TOOLS:
                continue
            content = msg.get("content")
            meta = msg.get("meta")
            out.append((name, args, content if isinstance(content, str) else "", meta if isinstance(meta, dict) else {}))
    return out


async def _item_versions(db, workspace_id: uuid.UUID) -> tuple[set[str], dict[str, set[str]]]:
    """`(every item id Tret uploaded, {accepted item id: the versions (sha256) accepted})`
    for the workspace's saved files. Only the three JSON fields it needs, not the
    findings' payloads (which carry the saved content). An item accepted with no
    recorded version is in the dict with an empty set."""
    item = Finding.payload["upload"]["item_id"].as_string()
    rows = await db.execute(
        select(
            item,
            Finding.payload["accepted_as_input"]["by"].as_string(),
            Finding.payload["accepted_as_input"]["sha256"].as_string(),
        )
        .join(Project, Project.id == Finding.project_id)
        .where(Project.workspace_id == workspace_id, Finding.schema_slug == "connected_write", item.is_not(None))
    )
    uploaded: set[str] = set()
    accepted: dict[str, set[str]] = {}
    for item_id, by, sha in rows.all():
        if not item_id:
            continue
        uploaded.add(str(item_id))
        if by is not None or sha is not None:
            accepted.setdefault(str(item_id), set()).update([str(sha)] if sha else [])
    return uploaded, accepted


async def load_earlier_results(
    db,
    run: Run,
    *,
    workspace_id: uuid.UUID | None,
    max_turns: int = MAX_EARLIER_TURNS,
    max_chars: int = MAX_EARLIER_CHARS,
    max_result_chars: int = MAX_RESULT_CHARS,
) -> EarlierResults:
    """The earlier turns' tool results for `run`'s number check, oldest first. Empty
    for a run with no conversation or no workspace, and for a delegated child."""
    if run.conversation_id is None or workspace_id is None or run.parent_run_id is not None:
        return EarlierResults()
    # One query: same conversation, same project (so same workspace), strictly
    # earlier, never a delegated child (its answer reaches the parent as the parent's
    # own result), newest first.
    rows = (
        await db.execute(
            select(Run.messages)
            .join(Project, Project.id == Run.project_id)
            .where(
                Run.conversation_id == run.conversation_id,
                Run.project_id == run.project_id,
                Project.workspace_id == workspace_id,
                Run.parent_run_id.is_(None),
                Run.id != run.id,
                Run.created_at < run.created_at,
            )
            .order_by(Run.created_at.desc())
            .limit(max_turns)
        )
    ).all()
    # Newest turn first, each turn's results newest first, until the text budget is
    # spent; `kept` ends up oldest turn first, each turn in its own order.
    kept: list[list[tuple[str, dict, str, dict]]] = []
    spent = 0
    for (messages,) in rows:
        take: list[tuple[str, dict, str, dict]] = []
        full = True
        for name, args, content, meta in reversed(_turn_results(messages)):
            content = content[:max_result_chars]
            if spent + len(content) > max_chars:
                full = False
                break
            spent += len(content)
            take.append((name, args, content, meta))
        take.reverse()
        if take:
            kept.append(take)
        if not full:
            break
    kept.reverse()
    flat = [item for turn in kept for item in turn]
    if not flat:
        return EarlierResults()

    doc_ids = {
        d for d in (_read_document_id(n, a, m) for n, a, _, m in flat if n in READ_TOOLS) if d is not None
    }
    docs: dict[uuid.UUID, tuple[SimpleNamespace, str | None]] = {}
    uploaded: set[str] = set()
    accepted: dict[str, set[str]] = {}
    if doc_ids:
        # Only what `doc_written_by_tret` and the version check read; never the text.
        found = await db.execute(
            select(Document.id, Document.source_kind, Document.meta, Document.sha256)
            .join(Project, Project.id == Document.project_id)
            .where(Document.id.in_(doc_ids), Project.workspace_id == workspace_id)
        )
        docs = {
            did: (SimpleNamespace(source_kind=kind, meta=meta), sha) for did, kind, meta, sha in found.all()
        }
        if docs:
            uploaded, accepted = await _item_versions(db, workspace_id)

    results = EarlierResults()
    for name, args, content, meta in flat:
        marked = content.lstrip().startswith(GENERATED_MARKER)
        excluded = marked
        if name in READ_TOOLS:
            did = _read_document_id(name, args, meta)
            found_doc = docs.get(did) if did is not None else None
            if found_doc is not None:
                doc, sha = found_doc
                excluded = doc_written_by_tret(doc, uploaded, set(accepted))
                if marked and not excluded:
                    # Marked when it was read, accepted since: only the version that
                    # was accepted counts, never an older or newer one.
                    item_id = str((doc.meta or {}).get("item_id") or "")
                    excluded = not (sha and sha in accepted.get(item_id, ()))
        results.append(EarlierResult(name=name, content=content, arguments=args, meta=meta, excluded=excluded))
    return results
