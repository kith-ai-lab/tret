"""Saving a chat reply's file to the member's OneDrive/SharePoint (R19, R02).

Two endpoints under a conversation, used by the "Save to folder" button on an
HTML deliverable:

  GET  /api/chat/{id}/write-targets   where a file from this session may be saved
  POST /api/chat/{id}/files           save an assistant message's block (HTML, md, csv, json, txt) there

A save is NOT a parallel upload path. It records the same `connected_write`
Finding the `propose_connected_write` tool records (create-only into the
target's `tret/` folder, sha256 of the bytes, audit sidecar) and runs it through
the same `_decide` -> `_upload_connected_write` pipeline. A name already in the
folder is not an error: the upload is renamed (a second file next to the first),
and the response names the file actually written. The bytes are not
client-supplied: the server reads them from the named assistant message (a fenced
block, or the whole reply) or from a file the model drafted with `draft_file`
(`document_id`), and attributes them to that message's own run, so a member
cannot forge a model's provenance onto content they wrote. The one exception is
a member EDIT (`content`): the member's own text for an addressed deliverable
(a fence or a drafted file, which picks the run and message credited). It is
always saved as the next version and is labelled `edited_by_member` in the
finding, so it is never passed off as the model's output. The requesting
member must hold the approver role and is the approver: clicking Save is their own
act, stamped on the approval. It is
recorded with purpose "auto" (an approval that is not a review), so saving a file
never counts as quality evidence about the model that wrote it.

Cohort edition: saves are versioned and, when the workspace's `autosave`
guardrail is on, automatic. Every deliverable of a finished reply is saved by
`autosave_reply` through the same `write_block` the Save button uses, as
`<stem>-v1.<ext>`, `-v2`, ... (N = 1 + the earlier saves of that stem in the
conversation, auto or manual); nothing is overwritten.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import re
import uuid
from datetime import timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from tret.api.auth import current_user
from tret.api.findings import _decide
from tret.api.chat_preview import (
    SAVEABLE_FENCES,
    fenced_blocks,
    joined_message,
    origin_message,
)
from tret.api.workspace import (
    ROLE_RANK,
    WorkspaceContext,
    current_workspace,
    project_in_workspace,
    require_workspace_approver,
)
from tret.config import get_settings
from tret.db.engine import get_db, get_session_factory
from tret.db.models import Conversation, Document, Finding, Project, Run, User, Workspace, WorkspaceMember, utcnow
from tret.engine.tools import MAX_CONNECTED_WRITE_CONTENT_BYTES
from tret.services import connections as connections_service
from tret.services import working_files
from tret.services.edition import resolve_edition
from tret.services.guardrails import resolve_guardrails
from tret.storage import document_bytes

log = logging.getLogger(__name__)

# Autosave stops at this many blocks per reply; the rest stay available for the Save button.
MAX_AUTOSAVE_BLOCKS = 10

# One lock per conversation (within this process): version numbers are read from the
# earlier saves and the new finding is committed under it, so two saves of one stem
# cannot both become v1.
_save_locks: dict[uuid.UUID, tuple[asyncio.Lock, int]] = {}


@contextlib.asynccontextmanager
async def _conversation_save_lock(conversation_id: uuid.UUID):
    lock, users = _save_locks.get(conversation_id) or (asyncio.Lock(), 0)
    _save_locks[conversation_id] = (lock, users + 1)
    try:
        async with lock:
            yield
    finally:
        lock, users = _save_locks[conversation_id]
        if users <= 1:
            del _save_locks[conversation_id]
        else:
            _save_locks[conversation_id] = (lock, users - 1)


async def _has_workspace_role(db: AsyncSession, workspace_id: uuid.UUID, user_id: uuid.UUID, min_role: str) -> bool:
    """Whether `user_id` ranks at or above `min_role` in the workspace: the check
    `require_workspace_role` makes for a request, for work done outside one."""
    role = (
        await db.execute(
            select(WorkspaceMember.role).where(
                WorkspaceMember.workspace_id == workspace_id, WorkspaceMember.user_id == user_id
            )
        )
    ).scalar_one_or_none()
    return role is not None and ROLE_RANK.get(role, -1) >= ROLE_RANK[min_role]

router = APIRouter(prefix="/api/chat", tags=["chat"])

# What the member sees (and the 409 body) when there is nowhere to save.
NO_OUTPUT_FOLDER_MESSAGE = (
    "No output folder set. Attach a folder to this session (+ → Add OneDrive folder) or add an "
    "output folder in Settings → Connections."
)


class SaveFileBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filename: str = Field(min_length=1, max_length=400)
    # Index into the conversation's messages (an assistant message, the first of
    # a continued reply), and which part of it to save: `block` = the 0-based
    # HTML block (older clients), `fence` = the 0-based fenced block of ANY
    # saveable language (md/csv/json/txt/html; the extension and content type
    # follow its language), neither = the whole message content.
    message: int = Field(ge=0)
    block: int | None = Field(default=None, ge=0)
    fence: int | None = Field(default=None, ge=0)
    # A file the model drafted with `draft_file` (a generated Document of this
    # conversation), saved instead of a block of the message text.
    document_id: uuid.UUID | None = None
    # A MEMBER EDIT of the addressed deliverable (exactly one of `fence` or
    # `document_id` says which): these are the bytes written, as the next version.
    content: str | None = Field(default=None, max_length=4_194_304)
    target_slug: str | None = None


# Extensions that mean the same thing: a name already ending in one of a
# group does not get another appended (`x.htm` stays, never `x.htm.html`).
_SEGMENT_MAX_CHARS = 200  # `safe_upload_filename`'s per-name limit
_EXTENSION_GROUPS = (("html", "htm"), ("md", "markdown"), ("txt", "text"))


def _with_extension(name: str, ext: str) -> str:
    """`name` ending in `.ext` (or an equivalent extension), appended otherwise.

    The result still respects `safe_upload_path`'s length limit: the stem is
    trimmed, never the extension."""
    equivalents = next((g for g in _EXTENSION_GROUPS if ext in g), (ext,))
    lowered = name.lower()
    if any(lowered.endswith(f".{e}") for e in equivalents):
        return name
    suffix = f".{ext}"
    directory, sep, base = name.rpartition("/")
    # Two limits: 200 chars per segment (`safe_upload_filename`), 400 for the path.
    room = min(
        _SEGMENT_MAX_CHARS - len(suffix),
        connections_service.UPLOAD_PATH_MAX_CHARS - len(directory) - len(sep) - len(suffix),
    )
    base = base[: max(room, 1)]
    # Trimming can leave trailing dots/spaces, which `safe_upload_path` refuses.
    base = re.sub(r"[. ]+$", "", base) or "file"
    return f"{directory}{sep}{base}{suffix}"


async def _conversation(db: AsyncSession, ctx: WorkspaceContext, conversation_id: uuid.UUID) -> Conversation:
    conv = await db.get(Conversation, conversation_id)
    if conv is None or await project_in_workspace(db, conv.project_id, ctx.id) is None:
        raise HTTPException(404, "Conversation not found")
    return conv


async def _targets_for(
    db: AsyncSession, workspace_id: uuid.UUID, conv: Conversation
) -> tuple[list[tuple[connections_service.WriteTarget, str]], str | None]:
    """`(targets, reason_if_none)`: the session's folders (cohort only) then the
    workspace's output folders, each tagged "session" / "workspace". Empty with
    a reason when the connection is unusable, lacks write access, or there is
    simply no folder."""
    workspace = await db.get(Workspace, workspace_id)
    cohort = resolve_edition(workspace.settings if workspace else None, get_settings().edition) == "cohort"
    try:
        conn = await connections_service.ensure_connection_usable(db, workspace_id, connections_service.M365)
        if not connections_service.connection_has_write_scopes(conn):
            return [], (
                "This workspace's Microsoft 365 connection does not have write access. An admin "
                "needs to reconnect it with write permission in Settings → Connections."
            )
        resolved = await connections_service.resolve_write_targets(
            db, workspace_id, session_folders=conv.connected_folders, include_session=cohort
        )
    except connections_service.ConnectionUnavailable as e:
        return [], e.reason
    if not resolved:
        return [], NO_OUTPUT_FOLDER_MESSAGE
    return resolved, None


@router.get("/{conversation_id}/write-targets")
async def get_write_targets(
    conversation_id: uuid.UUID,
    user: User = Depends(current_user),
    ctx: WorkspaceContext = Depends(current_workspace),
    db: AsyncSession = Depends(get_db),
):
    conv = await _conversation(db, ctx, conversation_id)
    resolved, reason = await _targets_for(db, ctx.id, conv)
    return {
        "targets": [
            {"slug": t.slug, "label": t.label, "path": t.path, "kind": kind} for t, kind in resolved
        ],
        "reason_if_none": reason,
    }


@router.post("/{conversation_id}/files")
async def save_file(
    conversation_id: uuid.UUID,
    body: SaveFileBody,
    user: User = Depends(current_user),
    ctx: WorkspaceContext = Depends(require_workspace_approver),
    db: AsyncSession = Depends(get_db),
):
    conv = await _conversation(db, ctx, conversation_id)
    resolved, reason = await _targets_for(db, ctx.id, conv)
    if not resolved:
        # One code for "nowhere to save" however it came about; the message says which.
        message = NO_OUTPUT_FOLDER_MESSAGE if reason == NO_OUTPUT_FOLDER_MESSAGE else (reason or NO_OUTPUT_FOLDER_MESSAGE)
        raise HTTPException(409, {"code": "no_output_folder", "message": message})
    by_slug = {t.slug: (t, kind) for t, kind in resolved}
    if body.target_slug is not None:
        if body.target_slug not in by_slug:
            raise HTTPException(404, f"Unknown target '{body.target_slug}'. Allowed: {sorted(by_slug)}")
        target, kind = by_slug[body.target_slug]
    else:
        target, kind = resolved[0]

    try:
        safe_name = connections_service.safe_upload_path(body.filename)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e

    # The bytes come from the stored message or a drafted file, never from the
    # request, except a member edit (`content`), which is labelled as such.
    messages = conv.messages or []
    joined = joined_message(messages, body.message)
    if joined is None:
        raise HTTPException(404, "Message not found")
    text, origins = joined
    # Which part of a continued reply the saved block starts in; that part's
    # run is credited. Stays the first message for a whole-reply save.
    origin = origins[0][1]
    fence_index: int | None = None
    doc: Document | None = None
    run: Run | None = None
    binary: bytes | None = None  # an Office file `convert_file` made: saved as its own bytes
    if body.block is not None and body.fence is not None:
        raise HTTPException(422, "send either `block` or `fence`, not both")
    if body.content is not None:
        if (body.fence is None) == (body.document_id is None) or body.block is not None:
            raise HTTPException(422, "an edit names exactly one of `fence` or `document_id`")
    if body.document_id is not None:
        if body.block is not None or body.fence is not None:
            raise HTTPException(422, "a drafted file is saved by `document_id` alone, without `block` or `fence`")
        if not 0 <= body.message < len(messages) or messages[body.message].get("role") != "assistant":
            raise HTTPException(404, "Message not found")
        doc = await _drafted_document(db, conv, body.document_id)
        try:
            raw = await document_bytes(doc, get_settings())
            if doc.content_type in working_files.OFFICE_CONTENT_TYPES:
                # A Word, PowerPoint or Excel file the engine made from a draft.
                # A member edit is text, so it cannot apply to one.
                if body.content is not None:
                    raise HTTPException(422, "A Word, PowerPoint or Excel file cannot be edited here")
                binary, content = raw, ""
            else:
                content = raw.decode("utf-8")
        except FileNotFoundError:
            raise HTTPException(404, "Document not found") from None
        except UnicodeDecodeError:
            raise HTTPException(422, "This draft is not a text file") from None
        _, _, draft_ext = doc.filename.rpartition(".")
        if draft_ext and draft_ext != doc.filename:
            safe_name = _with_extension(safe_name, draft_ext.lower())
        run = await _run_of_draft(db, conv, doc)
        if run is None:
            raise HTTPException(409, {"code": "no_run", "message": "This draft has no run to attribute a saved file to."})
    elif body.fence is not None:
        fences = fenced_blocks(text)
        if body.fence >= len(fences):
            raise HTTPException(404, "Block not found")
        fence = fences[body.fence]
        saveable = SAVEABLE_FENCES.get(fence.lang)
        if saveable is None:
            raise HTTPException(422, f"A '{fence.lang or 'plain'}' block cannot be saved as a file")
        safe_name = _with_extension(safe_name, saveable[0])
        content = fence.body
        fence_index = fence.index
        origin = origin_message(origins, fence.start)
    elif body.block is None:
        content = text
    else:
        blocks = [f for f in fenced_blocks(text) if f.lang in ("html", "htm")]
        if body.block >= len(blocks):
            raise HTTPException(404, "HTML block not found")
        content = blocks[body.block].body
        fence_index = blocks[body.block].index
        origin = origin_message(origins, blocks[body.block].start)
    edited_from: dict | None = None
    if body.content is not None:
        content = body.content
        edited_from = {"document_id": str(doc.id)} if doc is not None else {"message": body.message, "fence": fence_index}
    # The finding's run is the run of the part the block starts in (or that wrote
    # the drafted file), never a client choice.
    if run is None:
        run = await _run_of_message(db, conv, messages[origin])
    if run is None:
        raise HTTPException(409, {"code": "no_run", "message": "This reply has no run to attribute a saved file to."})

    workspace = await db.get(Workspace, ctx.id)
    cohort = resolve_edition(workspace.settings if workspace else None, get_settings().edition) == "cohort"
    # The reply's own first message addresses the saved block, the same way the
    # buttons do; `fence` is its index among ALL fenced blocks (None = whole reply).
    return await write_block(
        db,
        conv=conv,
        workspace_id=ctx.id,
        user_id=user.id,
        user_name=user.display_name,
        run=run,
        target=target,
        kind=kind,
        filename=safe_name,
        content=content,
        version=cohort or edited_from is not None,  # an edit never takes the previous name
        auto=False,
        message=body.message,
        fence=fence_index,
        document_id=str(doc.id) if doc is not None else None,
        edited_from=edited_from,
        binary=binary,
        content_type=doc.content_type if binary is not None else None,
    )


async def _drafted_document(db: AsyncSession, conv: Conversation, document_id: uuid.UUID) -> Document:
    """A file `draft_file` wrote in this conversation, or 404."""
    doc = await db.get(Document, document_id)
    if (
        doc is None
        or doc.source_kind != "generated"
        or doc.project_id != conv.project_id
        or (doc.meta or {}).get("scope") != str(conv.id)
    ):
        raise HTTPException(404, "Document not found")
    return doc


async def _run_of_draft(db: AsyncSession, conv: Conversation, doc: Document) -> Run | None:
    """The run that last wrote a drafted file, when it belongs to `conv`."""
    try:
        run = await db.get(Run, uuid.UUID(str((doc.meta or {}).get("run_id"))))
    except ValueError:
        return None
    return run if run is not None and run.conversation_id == conv.id else None


async def _run_of_message(db: AsyncSession, conv: Conversation, msg: dict) -> Run | None:
    """The run an assistant message came from, when it belongs to `conv`."""
    raw_run_id = msg.get("run_id")
    if not raw_run_id:
        return None
    try:
        run = await db.get(Run, uuid.UUID(str(raw_run_id)))
    except ValueError:
        return None
    return run if run is not None and run.conversation_id == conv.id else None


# ── versions ─────────────────────────────────────────────────────────────────
_VERSION_SUFFIX = re.compile(r"^(?P<stem>.+)-v\d+$")


def _split_name(name: str) -> tuple[str, str]:
    """`(stem, extension)` of a (possibly foldered) file name, extension without the dot."""
    directory, sep, base = name.rpartition("/")
    stem, dot, ext = base.rpartition(".")
    if not dot or not stem:
        return name, ""
    return f"{directory}{sep}{stem}", ext


def _version_key(name: str) -> tuple[str, str]:
    """What two saves share when they are versions of one file: the stem without
    any `-vN`, and the extension (html/htm, md/markdown, txt/text count as one)."""
    stem, ext = _split_name(name)
    m = _VERSION_SUFFIX.match(stem)
    if m:
        stem = m.group("stem")
    ext = ext.lower()
    group = next((g for g in _EXTENSION_GROUPS if ext in g), (ext,))
    return stem.lower(), group[0]


def versioned_name(name: str, earlier: list[str]) -> str:
    """`name` as `<stem>-v<N>.<ext>`, N = 1 + how many of the `earlier` saved
    names are versions of the same stem. The length limits still hold: the stem
    is trimmed, never the suffix."""
    key = _version_key(name)
    n = 1 + sum(1 for e in earlier if _version_key(e) == key)
    stem, ext = _split_name(name)
    m = _VERSION_SUFFIX.match(stem)
    if m:
        stem = m.group("stem")
    tail = f"-v{n}" + (f".{ext}" if ext else "")
    directory, sep, base = stem.rpartition("/")
    room = min(
        _SEGMENT_MAX_CHARS - len(tail),
        connections_service.UPLOAD_PATH_MAX_CHARS - len(directory) - len(sep) - len(tail),
    )
    base = re.sub(r"[. ]+$", "", base[: max(room, 1)]) or "file"
    return f"{directory}{sep}{base}{tail}"


async def _earlier_saves(db: AsyncSession, conv: Conversation) -> list[str]:
    """The names of this conversation's chat saves so far, auto or manual: the
    `saved_files` of its replies. A save whose upload failed took no version."""
    rows = (
        await db.execute(
            select(Finding.payload)
            .join(Run, Run.id == Finding.run_id)
            .where(Run.conversation_id == conv.id, Finding.schema_slug == "connected_write")
        )
    ).scalars()
    names: list[str] = []
    for payload in rows:
        payload = payload or {}
        if payload.get("saved_from") != "chat_save" or not payload.get("filename"):
            continue
        status = (payload.get("upload") or {}).get("status")
        if status and status != "uploaded":
            continue
        names.append(str(payload["filename"]))
    return names


# A save whose upload has not been decided counts as a save only this long: a process
# that died between committing the finding and deciding it must not block every retry.
SAVE_IN_PROGRESS_SECONDS = 120


def _same_destination(payload: dict, target: connections_service.WriteTarget, kind: str) -> bool:
    """The earlier save went to the same connection folder: slug, path, kind and,
    for a session folder, the drive and item it resolved to."""
    if payload.get("target_slug") != target.slug or payload.get("target_path") != target.path:
        return False
    if payload.get("target_kind", kind) != kind:
        return False
    resolved = payload.get("target_resolved") or {}
    return resolved.get("drive_id", target.drive_id) == target.drive_id and resolved.get("item_id", target.item_id) == target.item_id


def recent(finding: Finding) -> bool:
    """True while a save nobody has decided yet may still be going on:
    created less than `SAVE_IN_PROGRESS_SECONDS` ago."""
    created = finding.created_at
    if created is None:
        return True
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return (utcnow() - created).total_seconds() < SAVE_IN_PROGRESS_SECONDS


async def _latest_save(
    db: AsyncSession,
    conv: Conversation,
    filename: str,
    target: connections_service.WriteTarget,
    kind: str,
) -> Finding | None:
    """The newest earlier chat save of this file in `conv` to the same folder
    (`target`): the same name (a version of the same stem and extension). A save
    whose upload failed, or that was rejected, is not a save; one with no upload
    status yet counts only while it is recent (`SAVE_IN_PROGRESS_SECONDS`). The
    caller compares it only when it is of the same drafted document too: a
    different draft's bytes are never "unchanged"."""
    key = _version_key(filename)
    rows = (
        await db.execute(
            select(Finding)
            .join(Run, Run.id == Finding.run_id)
            .where(Run.conversation_id == conv.id, Finding.schema_slug == "connected_write")
            .order_by(Finding.created_at.desc())
        )
    ).scalars()
    for f in rows:
        payload = f.payload or {}
        if payload.get("saved_from") != "chat_save" or not payload.get("filename"):
            continue
        status = (payload.get("upload") or {}).get("status")
        if f.status == "rejected" or status not in (None, "uploaded"):
            continue
        if status is None and not recent(f):
            continue
        if _version_key(str(payload["filename"])) != key or not _same_destination(payload, target, kind):
            continue
        return f
    return None


def _unchanged_result(finding: Finding) -> dict:
    """`write_block`'s result for a save that would repeat the latest one byte for byte."""
    payload = finding.payload or {}
    upload = payload.get("upload") or {}
    audit = payload.get("audit") or {}
    name = str(payload["filename"])
    return {
        "finding_id": str(finding.id),
        "status": "uploaded" if upload.get("status") == "uploaded" else "pending",
        "filename": (upload.get("path") or "").rpartition("/")[2] or name,
        "requested_filename": name,
        "path": upload.get("path"),
        "web_url": upload.get("web_url"),
        "sha256": upload.get("sha256") or payload.get("content_sha256"),
        "audit_filename": audit.get("filename") if audit and not audit.get("error") else None,
        "error": None,
        "unchanged": True,
    }


async def write_block(
    db: AsyncSession,
    *,
    conv: Conversation,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    user_name: str,
    run: Run,
    target: connections_service.WriteTarget,
    kind: str,
    filename: str,
    content: str,
    version: bool,
    auto: bool,
    message: int,
    fence: int | None,
    document_id: str | None = None,
    edited_from: dict | None = None,
    binary: bytes | None = None,
    content_type: str | None = None,
) -> dict:
    """Save one block's bytes: the body of the Save button AND of autosave, so
    the finding, the audit sidecar and the `saved_files` entry are identical.
    `filename` is already safe and carries its extension; with `version` it
    becomes the conversation's next `<stem>-v<N>.<ext>`. `binary` is an Office
    file's own bytes (with its `content_type`): it is uploaded from the stored
    document, hash-checked at approval, instead of as inline text."""
    data = binary if binary is not None else content.encode("utf-8")
    if not data:
        raise HTTPException(422, "content is empty")
    if len(data) > MAX_CONNECTED_WRITE_CONTENT_BYTES:
        raise HTTPException(413, f"content is {len(data)} bytes, over the {MAX_CONNECTED_WRITE_CONTENT_BYTES} byte limit")
    from tret.engine.tools import _connected_write_content_type  # content type by extension

    sha = hashlib.sha256(data).hexdigest()
    async with _conversation_save_lock(conv.id):
        # Saving the same bytes again is not a new version: answer with the save that has them.
        latest = await _latest_save(db, conv, filename, target, kind)
        if (
            latest is not None
            and (latest.payload or {}).get("content_sha256") == sha
            and str((latest.payload or {}).get("document_id") or "") == str(document_id or "")
        ):
            return _unchanged_result(latest)
        safe_name = versioned_name(filename, await _earlier_saves(db, conv)) if version else filename
        finding = _chat_save_finding(
            conv=conv, run=run, target=target, kind=kind, safe_name=safe_name, content=content,
            data=data, sha=sha, user_id=user_id, auto=auto, message=message, fence=fence,
            document_id=document_id, edited_from=edited_from,
            content_type=content_type or _connected_write_content_type(safe_name),
            as_document=binary is not None,
        )
        db.add(finding)
        await db.flush()
        finding_id = finding.id
        await db.commit()

    await _decide(
        db, finding_id, "approve",
        "Saved automatically after the chat turn" if auto else "Saved by the member from the chat",
        approver_id=user_id, approver_name=user_name, workspace_id=workspace_id, auto=True,
    )
    saved = await db.get(Finding, finding_id, populate_existing=True)
    payload = saved.payload or {}
    upload = payload.get("upload") or {}
    audit = payload.get("audit") or {}
    return {
        "finding_id": str(finding_id),
        "status": "uploaded" if upload.get("status") == "uploaded" else "failed",
        # The name actually written: a rename can differ from the one asked for.
        "filename": (upload.get("path") or "").rpartition("/")[2] or safe_name,
        "requested_filename": safe_name,
        "path": upload.get("path"),
        "web_url": upload.get("web_url"),
        "sha256": upload.get("sha256") or sha,
        "audit_filename": audit.get("filename") if audit and not audit.get("error") else None,
        "error": upload.get("error"),
        "unchanged": False,
    }


def _chat_save_finding(
    *, conv, run, target, kind, safe_name, content, data, sha, user_id, auto, message, fence, content_type,
    document_id=None, edited_from=None, as_document=False,
) -> Finding:
    finding = Finding(
        run_id=run.id,
        project_id=conv.project_id,
        pack_id=None,
        schema_slug="connected_write",
        subject={"target": target.slug, "filename": safe_name},
        payload={
            "target_slug": target.slug,
            "target_label": target.label,
            "target_path": target.path,
            "filename": safe_name,
            "relative_dir": safe_name.rpartition("/")[0],
            "content_type": content_type,
            # An Office file is uploaded from its stored document, never as text.
            "source": (
                {"kind": "document", "document_id": document_id, "content_type": content_type}
                if as_document
                else {"kind": "inline", "content": content}
            ),
            "size": len(data),
            "content_sha256": sha,
            "target_kind": kind,
            **(
                {"target_resolved": connections_service.write_target_to_dict(target, kind)}
                if kind == "session"
                else {}
            ),
            # A name already taken gets a renamed second file next to it
            # (the default upload behaviour), never a refusal and never an overwrite.
            "conflict": "rename",
            "saved_from": "chat_save",
            # Which block of which reply this is, so the chat can show it next to its Save button.
            "message": message,
            "fence": fence,
            **({"auto": True} if auto else {}),
            # A file the model drafted with draft_file: which one (the bytes are its).
            **({"document_id": document_id} if document_id else {}),
            # The member's own text for an addressed deliverable, never the model's.
            **({"edited_by_member": True, "edited_from": edited_from} if edited_from else {}),
            "upload": None,
        },
        provenance={
            "model": run.model_used,
            "saved_by_user": str(user_id),
            "via": (
                "autosave after the chat turn"
                if auto
                else "member edit, POST /api/chat/{id}/files" if edited_from else "POST /api/chat/{id}/files"
            ),
            **({"edited_by_user": str(user_id)} if edited_from else {}),
            "retrieved_values": [],
            "document_ids": [],
        },
        status="draft",
    )
    return finding


# ── autosave (cohort edition) ────────────────────────────────────────────────
def _slugify(text: str, limit: int = 60) -> str:
    """`slugify` of frontend/src/components/chat/deliverables.ts."""
    text = re.sub(r"[`*_\[\]()]", "", text).lower()
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return text[:limit].rstrip("-")


def _html_title_slug(html: str) -> str:
    m = re.search(r"<title[^>]*>([^<]{1,80})</title>", html, re.IGNORECASE)
    return _slugify(m.group(1).strip()) if m else ""


def _first_heading_slug(markdown: str) -> str:
    in_fence = False
    for raw in re.split(r"\r\n?|\n", markdown):
        line = raw.rstrip()
        if re.fullmatch(r"\s*```+\s*([\w+-]*)\s*", line):  # an opening or closing fence toggles
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = re.match(r"#{1,4}\s+(.*)$", line)
        if m and (slug := _slugify(m.group(1))):
            return slug
    return ""


def saveable_blocks(text: str) -> list[tuple[int, str, str]]:
    """`[(fence_index, filename, body)]` for the saveable blocks of a reply, named
    as the Save button names them (`saveableBlocks` in deliverables.ts): the HTML
    title, or a markdown block's own first heading, else the reply's first
    heading, else "deliverable"; a name used twice in one reply gets "-2", "-3"."""
    reply_slug = _first_heading_slug(text)
    used: dict[str, int] = {}
    out: list[tuple[int, str, str]] = []
    for fence in fenced_blocks(text):
        saveable = SAVEABLE_FENCES.get(fence.lang)
        if saveable is None:
            continue
        ext = saveable[0]
        own = _html_title_slug(fence.body) if ext == "html" else _first_heading_slug(fence.body) if ext == "md" else ""
        stem = own or reply_slug or "deliverable"
        key = f"{stem}.{ext}"
        used[key] = used.get(key, 0) + 1
        n = used[key]
        out.append((fence.index, key if n == 1 else f"{stem}-{n}.{ext}", fence.body))
    return out


def first_message_of_reply(messages: list[dict], last: int) -> int:
    """Index of the first assistant message of the reply that message `last`
    ends: the one block saves are addressed by (continuations join to it)."""
    i = last
    while i > 0 and (messages[i].get("continuation") or messages[i].get("role") != "assistant"):
        i -= 1
    return i


def _draft_version(d: Document) -> int:
    return int((d.meta or {}).get("draft_version") or 1)


async def _already_saved_shas(db: AsyncSession, conv: Conversation) -> set[tuple[str, str]]:
    """`(document_id, sha256)` of every drafted file this conversation already has a
    `connected_write` for: a chat save of it (`payload.document_id`) or the model's
    own `propose_connected_write(document_id=...)` (`payload.source`)."""
    rows = (
        await db.execute(
            select(Finding.payload)
            .join(Run, Run.id == Finding.run_id)
            .where(Run.conversation_id == conv.id, Finding.schema_slug == "connected_write")
        )
    ).scalars()
    seen: set[tuple[str, str]] = set()
    for payload in rows:
        payload = payload or {}
        if (payload.get("upload") or {}).get("status") not in (None, "uploaded"):
            continue  # a failed upload saved nothing
        source = payload.get("source") or {}
        doc_id = payload.get("document_id") or (source.get("document_id") if source.get("kind") == "document" else None)
        sha = payload.get("content_sha256") or source.get("sha256")
        if doc_id and sha:
            seen.add((str(doc_id), str(sha)))
    return seen


async def drafted_files_of_runs(db: AsyncSession, conv: Conversation, run_ids: set[str]) -> list[Document]:
    """The generated Documents of `conv` whose latest write was by one of `run_ids`
    (any version, superseded or not), ordered by filename then draft version."""
    if not run_ids:
        return []
    rows = (
        await db.execute(
            select(Document)
            .options(defer(Document.extracted_text))
            .where(
                Document.project_id == conv.project_id,
                Document.source_kind == "generated",
                Document.meta["scope"].as_string() == str(conv.id),
            )
        )
    ).scalars()
    out = [d for d in rows if str((d.meta or {}).get("run_id")) in run_ids]
    out.sort(key=lambda d: (d.filename, _draft_version(d)))
    return out


async def _autosave_drafts(
    db: AsyncSession, conv: Conversation, messages: list[dict], first: int, last: int
) -> list[tuple[Document, str]]:
    """`[(document, text)]`: the newest version of each file this reply drafted, as
    text, leaving out what cannot or need not be saved (not UTF-8, over the cap,
    already saved with these exact bytes)."""
    run_ids = {str(m["run_id"]) for m in messages[first : last + 1] if m.get("run_id")}
    newest: dict[str, Document] = {}
    for d in await drafted_files_of_runs(db, conv, run_ids):
        if (d.meta or {}).get("superseded_by"):
            continue
        prior = newest.get(d.filename)
        if prior is None or _draft_version(d) > _draft_version(prior):
            newest[d.filename] = d
    if not newest:
        return []
    done = await _already_saved_shas(db, conv)
    out: list[tuple[Document, str]] = []
    for d in sorted(newest.values(), key=lambda d: d.filename):
        if (str(d.id), d.sha256) in done or not 0 < d.byte_size <= MAX_CONNECTED_WRITE_CONTENT_BYTES:
            continue
        try:
            data = await document_bytes(d, get_settings())
            # An Office file is saved as its own bytes (`write_block(binary=...)`).
            out.append((d, "" if d.content_type in working_files.OFFICE_CONTENT_TYPES else data.decode("utf-8")))
        except (FileNotFoundError, UnicodeDecodeError):
            continue
        except Exception:  # noqa: BLE001 - one unreadable draft must not cancel the rest of the autosave
            log.warning("autosave could not read draft document %s", d.id, exc_info=True)
            continue
    return out


async def autosave_reply(conversation_id: uuid.UUID, last_message: int) -> list[dict]:
    """Save every saveable block of the reply that ends at message `last_message`
    to the session's folder, as the next version of each. Never raises: a
    failure is logged and nothing is recorded for it. Returns the save results
    (for tests); an empty list whenever nothing was saved.

    Cohort edition only, and only with the workspace's `autosave` guardrail on.
    A reply cut off at the output limit waits: it is saved once, joined, when
    the continuation that finishes it completes. A reply that ran out of steps
    is saved as it stands (its run is `failed`, but it kept its drafts)."""
    saved: list[dict] = []
    try:
        async with get_session_factory()() as db:
            conv = await db.get(Conversation, conversation_id)
            if conv is None:
                return saved
            project = await db.get(Project, conv.project_id)
            workspace = await db.get(Workspace, project.workspace_id) if project else None
            if workspace is None:
                return saved
            settings = get_settings()
            workspace_id = workspace.id
            if resolve_edition(workspace.settings, settings.edition) != "cohort":
                return saved
            if not resolve_guardrails(settings, workspace.settings).autosave:
                return saved
            messages = conv.messages or []
            if not 0 <= last_message < len(messages):
                return saved
            last = messages[last_message]
            if last.get("role") != "assistant":
                return saved
            # A run that stopped at its step limit is marked failed but kept its
            # drafts and answer: those are saved. Any other failure saves nothing.
            if last.get("status") != "completed" and last.get("stop_reason") != "out_of_steps":
                return saved
            if last.get("truncated") or last.get("stop_reason") == "max_tokens":
                return saved
            first = first_message_of_reply(messages, last_message)
            joined = joined_message(messages, first)
            if joined is None:
                return saved
            text, origins = joined
            blocks = saveable_blocks(text)
            drafts = await _autosave_drafts(db, conv, messages, first, last_message)
            if not blocks and not drafts:
                return saved
            resolved, _reason = await _targets_for(db, workspace_id, conv)
            # Only a session folder: never the workspace's shared output folder.
            session_targets = [(t, k) for t, k in resolved if k == "session"]
            if not session_targets:
                log.debug("autosave of conversation %s skipped: no session folder", conversation_id)
                return saved
            target, kind = session_targets[0]
            fences = {f.index: f for f in fenced_blocks(text)}
            # One list, one cap: the reply's fenced blocks, then the files it drafted.
            items: list[tuple[str, int | Document, str, str]] = [
                ("fence", index, name, body) for index, name, body in blocks
            ] + [("draft", d, d.filename, body) for d, body in drafts]
            if len(items) > MAX_AUTOSAVE_BLOCKS:
                log.info(
                    "autosave of conversation %s capped at %d of %d blocks",
                    conversation_id, MAX_AUTOSAVE_BLOCKS, len(items),
                )
                items = items[:MAX_AUTOSAVE_BLOCKS]
            for what, ref, name, body in items:
                try:
                    if what == "fence":
                        run = await _run_of_message(db, conv, messages[origin_message(origins, fences[ref].start)])
                    else:
                        run = await _run_of_draft(db, conv, ref)
                    if run is None or run.created_by is None:
                        continue
                    user = await db.get(User, run.created_by)
                    if user is None:
                        continue
                    # The same rule as the Save button: the sender must be an approver or above.
                    if not await _has_workspace_role(db, workspace_id, user.id, "approver"):
                        log.debug("autosave of conversation %s skipped: sender is not an approver", conversation_id)
                        return saved
                    office = what == "draft" and ref.content_type in working_files.OFFICE_CONTENT_TYPES
                    saved.append(
                        await write_block(
                            db,
                            conv=conv,
                            workspace_id=workspace_id,
                            user_id=user.id,
                            user_name=user.display_name,
                            run=run,
                            target=target,
                            kind=kind,
                            filename=connections_service.safe_upload_path(name),
                            content=body,
                            version=True,
                            auto=True,
                            message=first,
                            fence=ref if what == "fence" else None,
                            document_id=str(ref.id) if what == "draft" else None,
                            binary=await document_bytes(ref, settings) if office else None,
                            content_type=ref.content_type if office else None,
                        )
                    )
                except Exception:  # noqa: BLE001 - one block never stops the others, nor the turn
                    log.exception("autosave of %s %s of conversation %s failed", what, name, conversation_id)
                    await db.rollback()
                    await db.refresh(conv)  # a rollback expires it
    except Exception:  # noqa: BLE001 - autosave never fails the turn
        log.exception("autosave of conversation %s failed", conversation_id)
    return saved
