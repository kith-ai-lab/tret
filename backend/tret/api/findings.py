"""Findings, approvals (the blessing gate), and data requests.

The approver identity is stamped from the session — the API accepts no
approver field, by design.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import re
import shutil
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import load_only
from sqlalchemy.ext.asyncio import AsyncSession

from tret.api.auth import current_user
from tret.api.workspace import (
    WorkspaceContext,
    current_project,
    current_workspace,
    project_in_workspace,
    require_workspace_approver,
)
from tret.config import get_settings
from tret.db.engine import get_db, get_session_factory
from tret.db.models import Approval, DataRequest, Document, Finding, User
from tret.services import connections as connections_service
from tret.services import notifications
from tret.services import packaging as packaging_service
from tret.services.documents import ingest_document
from tret.services.edition import default_export_theme
from tret.services.export import strip_draft_status_banner
from tret.storage import document_local_path, get_store, package_key
from tret.services.outcomes import latest_approval_purposes, record_outcome_for_finding
from tret.services.auto_approve import AUTO_PURPOSE

router = APIRouter(prefix="/api", tags=["findings"])

log = logging.getLogger("tret.findings")

APPROVAL_ACTIONS = ("approve", "reject")
# Why a decision was made. Only 'review' is a verdict on the output and counts as
# quality evidence; 'packaging' approves a page map solely so it can be packaged.
# These are the purposes a client may send. A third STORED purpose, "auto" (an
# approval made by the workspace's auto-approve policy, `services/auto_approve.py`),
# is deliberately absent: only `_decide(..., auto=True)` writes it, so a person
# cannot claim an automatic approval, and it is not a review either.
APPROVAL_PURPOSES = ("review", "packaging")

# Wall-clock bound on one approval-time packaging run (Poppler per mode plus the
# pypdf verification pass over a few hundred pages). `packaging.run_packaging`
# enforces it by killing its child process; a package that cannot finish in this
# long is recorded as failed and can be retried.
PACKAGING_TIMEOUT_SECONDS = 600

# A "running" package record older than the deadline plus this slack belongs to a
# worker that died (process restart, crash) rather than one still packaging, so
# `package-retry` may take over. Anything younger is a live attempt: retrying it
# would race the first attempt's published files.
PACKAGING_STALE_GRACE_SECONDS = 60

# Packaging runs in a background task per approval (see `_start_packaging`), and
# each run spawns a Poppler/pypdf child process over a whole report, so how many
# run at once is capped. Further approvals queue inside their own task and show
# `queued: true` on the finding until they get a slot. Two at most, and only one
# on a single-CPU machine: two CPU-bound children sharing one vCPU just race each
# other toward the deadline (the 117-page statement that needs minutes alone).
PACKAGING_MAX_CONCURRENT = max(1, min(2, os.cpu_count() or 1))

# Written by `sweep_orphaned_packaging` over a "running" record found at boot.
PACKAGING_ORPHAN_ERROR = "server restarted during packaging; retry"

# Strong references to the in-flight packaging tasks: asyncio keeps only weak
# ones, so an unreferenced task can be garbage-collected mid-run. This is also
# what the shutdown drain in `tret/main.py` waits on, alongside the run and chat
# registries.
_packaging_tasks: set[asyncio.Task] = set()
# Findings with a task alive in THIS process (queued or running). A "running"
# record whose task is still here is live however old its timestamp, so
# `package-retry` must not take it over.
_packaging_active: set[uuid.UUID] = set()
# (event loop, semaphore): created lazily on the loop that first needs it, so a
# restarted loop (tests, reloads) never inherits a semaphore bound to a dead one.
_packaging_semaphore: tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None


def _finding_out(f: Finding, approvals: list[Approval] | None = None) -> dict:
    out = {
        "id": str(f.id),
        "run_id": str(f.run_id),
        "schema_slug": f.schema_slug,
        "subject": f.subject,
        "payload": f.payload,
        "provenance": f.provenance,
        "status": f.status,
        "created_at": f.created_at.isoformat() if f.created_at else None,
    }
    # Surfaced from provenance so clients need not dig for the cross-references
    # set when a newer verdict for the same case replaces an older draft.
    prov = f.provenance or {}
    if prov.get("superseded_by"):
        out["superseded_by"] = prov["superseded_by"]
    if prov.get("supersedes"):
        out["supersedes"] = prov["supersedes"]
    if approvals is not None:
        out["approvals"] = [
            {
                "action": a.action,
                "approver_id": str(a.approver_id),
                "note": a.note,
                "purpose": a.purpose,
                "channel": a.channel,
                "created_at": a.created_at.isoformat() if a.created_at else None,
            }
            for a in approvals
        ]
    return out


@router.get("/findings")
async def list_findings(
    status: str | None = None,
    schema_slug: str | None = None,
    run_id: uuid.UUID | None = None,
    limit: int = 100,
    user: User = Depends(current_user),
    ctx: WorkspaceContext = Depends(current_workspace),
    db: AsyncSession = Depends(get_db),
):
    project = await current_project(db, ctx.id)
    if project is None:
        return []
    q = (
        select(Finding)
        .where(Finding.project_id == project.id)
        .order_by(Finding.created_at.desc())
        .limit(min(limit, 500))
    )
    if status:
        q = q.where(Finding.status == status)
    if schema_slug:
        q = q.where(Finding.schema_slug == schema_slug)
    if run_id:
        q = q.where(Finding.run_id == run_id)
    findings = (await db.execute(q)).scalars().all()
    # One batched query for every listed finding: whether an approval was a
    # person's review, a packaging approval or automatic, without the per-row
    # detail fetch. Null when the finding has no approval row.
    purposes = await latest_approval_purposes(db, [f.id for f in findings])
    return [{**_finding_out(f), "approval_purpose": purposes.get(f.id)} for f in findings]


@router.get("/findings/{finding_id}")
async def get_finding(
    finding_id: uuid.UUID,
    user: User = Depends(current_user),
    ctx: WorkspaceContext = Depends(current_workspace),
    db: AsyncSession = Depends(get_db),
):
    f = await db.get(Finding, finding_id)
    if f is None or await project_in_workspace(db, f.project_id, ctx.id) is None:
        raise HTTPException(404, "Finding not found")
    approvals = (
        (await db.execute(select(Approval).where(Approval.finding_id == finding_id)))
        .scalars()
        .all()
    )
    return _finding_out(f, approvals)


class ApprovalBody(BaseModel):
    # Deliberately NO approver field — identity comes from the session. `forbid`
    # makes that refusal audible: a client that sends `approver`, `approver_id`
    # or `user_id` gets a 422 naming the field instead of a silently ignored
    # claim, so an attempt to sign someone else's name cannot look like a
    # success. Keep this in step with the frontend, which sends {action, note}.
    model_config = ConfigDict(extra="forbid")

    # Still validated by hand in `decide_finding` (its own 422 message), so the
    # enum here only documents the two values in the OpenAPI schema — the
    # TypeScript SDK's generated types (sdk/typescript) are built from it.
    action: str = Field(
        description="'approve' or 'reject'",
        json_schema_extra={"enum": list(APPROVAL_ACTIONS)},
    )
    note: str | None = Field(default=None, description="Optional reviewer comment")
    purpose: str | None = Field(
        default=None,
        description=(
            "'review' (default, also when null) or 'packaging'. Only a review counts as quality "
            "evidence for the run's model; 'packaging' is valid only for approving "
            "a package_map finding that is being approved just to be packaged."
        ),
        json_schema_extra={"enum": list(APPROVAL_PURPOSES)},
    )


@router.post("/findings/{finding_id}/approval")
async def decide_finding(
    finding_id: uuid.UUID,
    body: ApprovalBody,
    user: User = Depends(current_user),
    ctx: WorkspaceContext = Depends(require_workspace_approver),
    db: AsyncSession = Depends(get_db),
):
    # Plain values, read before any decision work (see `_decide`).
    result = await _decide(
        db, finding_id, body.action, body.note,
        approver_id=user.id, approver_name=user.display_name, workspace_id=ctx.id,
        purpose=body.purpose,
    )
    await _notify_collections_decided(db, [finding_id])
    return result


class DecideBatchBody(BaseModel):
    """`POST /findings/decide-batch`: one decision applied to several findings.
    No approver field, for the same reason as `ApprovalBody`."""

    model_config = ConfigDict(extra="forbid")

    finding_ids: list[uuid.UUID] = Field(min_length=1, max_length=200)
    action: str = Field(
        description="'approve' or 'reject'",
        json_schema_extra={"enum": list(APPROVAL_ACTIONS)},
    )
    note: str | None = Field(default=None, description="Optional reviewer comment")
    purpose: str | None = Field(
        default=None,
        description=(
            "'review' (default, also when null) or 'packaging'. Only a review counts as quality "
            "evidence for the run's model; 'packaging' is valid only for approving "
            "a package_map finding that is being approved just to be packaged."
        ),
        json_schema_extra={"enum": list(APPROVAL_PURPOSES)},
    )


@router.post("/findings/decide-batch")
async def decide_findings_batch(
    body: DecideBatchBody,
    user: User = Depends(current_user),
    ctx: WorkspaceContext = Depends(require_workspace_approver),
    db: AsyncSession = Depends(get_db),
):
    """Approve or reject several findings in one request (the collection run's
    review queue). Each finding is decided exactly as `POST /findings/{id}/
    approval` decides it, independently: one that is not decidable (already
    decided, not found) reports its own error and never stops the others."""
    if body.action not in APPROVAL_ACTIONS:
        raise HTTPException(422, "action must be 'approve' or 'reject'")
    purpose = "review" if body.purpose is None else body.purpose
    if purpose not in APPROVAL_PURPOSES:
        raise HTTPException(422, "purpose must be 'review' or 'packaging'")
    if purpose == "packaging" and body.action != "approve":
        raise HTTPException(422, "purpose 'packaging' is only valid with action 'approve': a rejection is always a review")
    # A refused item rolls the session back, which expires every ORM object it
    # holds, `user` and `ctx` included; touching them for the next item would
    # lazy-load outside a greenlet (MissingGreenlet). Read what is needed once.
    approver_id, approver_name, workspace_id = user.id, user.display_name, ctx.id
    results: list[dict] = []
    decided: list[uuid.UUID] = []
    seen: set[uuid.UUID] = set()
    for finding_id in body.finding_ids:
        if finding_id in seen:
            continue
        seen.add(finding_id)
        try:
            out = await _decide(
                db, finding_id, body.action, body.note,
                approver_id=approver_id, approver_name=approver_name,
                workspace_id=workspace_id, purpose=purpose,
            )
            results.append({"id": str(finding_id), "ok": True, "status": out["status"]})
            decided.append(finding_id)
        except HTTPException as e:
            with contextlib.suppress(Exception):
                await db.rollback()  # release the row lock of a refused decision
            results.append({"id": str(finding_id), "ok": False, "error": str(e.detail)})
        except Exception as e:  # noqa: BLE001 - one bad finding must not sink the batch
            log.exception("batch decision failed for finding %s", finding_id)
            with contextlib.suppress(Exception):
                await db.rollback()
            results.append({"id": str(finding_id), "ok": False, "error": f"{type(e).__name__}: {e}"})
    await _notify_collections_decided(db, decided)
    return {"results": results}


async def _notify_collections_decided(db: AsyncSession, finding_ids: list[uuid.UUID]) -> None:
    """Let a collection run re-derive the status of the targets behind these
    findings (`review` -> `packaging`/`rejected`): a cheap lookup here, the
    settle itself in a background task. Never raises: the decision has already
    committed, and collection status is re-derived again when packaging
    finishes."""
    try:
        from tret.services import collections as collections_service

        await collections_service.notify_decided(
            finding_ids, db=db, session_factory=get_session_factory
        )
    except Exception:  # noqa: BLE001 - bookkeeping must never fail a decision
        log.warning("collection status update after a decision failed", exc_info=True)


async def _decide(
    db: AsyncSession,
    finding_id: uuid.UUID,
    action: str,
    note: str | None,
    *,
    approver_id: uuid.UUID,
    approver_name: str,
    workspace_id: uuid.UUID,
    purpose: str | None = None,
    auto: bool = False,
    channel: str | None = None,
) -> dict:
    """Decide one finding: the body of `decide_finding`, shared with
    `decide_findings_batch`. Raises `HTTPException` (404/409/422) for a finding
    that cannot be decided. Takes plain values, never ORM objects: a refused
    item in a batch rolls the session back, which expires `User`/`Workspace`
    objects the next item would otherwise read. `None` purpose means 'review'.

    `auto=True` is the auto-approve policy's own path (`services/auto_approve.py`,
    called from inside a running tool): the approval is stored with purpose "auto"
    and the outcome re-score is skipped, because the run is still going (the
    engine scores it when it ends) and an automatic approval is not a review.

    `channel` records where the decision was made on the approval row: None = the
    app or an API client, "teams" = an approval card in Microsoft Teams."""
    if auto:
        purpose = AUTO_PURPOSE
    elif purpose is None:
        purpose = "review"
    if action not in APPROVAL_ACTIONS:
        raise HTTPException(422, "action must be 'approve' or 'reject'")
    if purpose not in APPROVAL_PURPOSES and not auto:
        raise HTTPException(422, "purpose must be 'review' or 'packaging'")
    if purpose == "packaging" and action != "approve":
        raise HTTPException(422, "purpose 'packaging' is only valid with action 'approve': a rejection is always a review")
    # Locked for the length of the decision: two approvers deciding the same
    # draft at the same moment would otherwise both read 'draft', both write an
    # approvals row, and the later commit would decide the status — so a reject
    # could be overwritten by a concurrent approve with no 409 anywhere. The
    # lock makes the second request re-read the committed status and lose to the
    # 'already decided' branch below.
    f = await db.get(Finding, finding_id, with_for_update=True, populate_existing=True)
    if f is None or await project_in_workspace(db, f.project_id, workspace_id) is None:
        raise HTTPException(404, "Finding not found")
    if auto and f.schema_slug == "package_map":
        raise HTTPException(422, "a package_map is never approved automatically")
    if purpose == "packaging" and f.schema_slug != "package_map":
        raise HTTPException(422, "purpose 'packaging' is only valid for a package_map finding")
    if f.status != "draft":
        raise HTTPException(409, f"Finding is already '{f.status}'")
    approval = Approval(
        finding_id=f.id,
        action=action,
        purpose=purpose,
        approver_id=approver_id,  # session-stamped
        note=note,
        channel=channel,
    )
    db.add(approval)
    f.status = new_status = "approved" if action == "approve" else "rejected"
    fid, slug = f.id, f.schema_slug
    if action == "approve" and f.schema_slug == "draft_section":
        # A stale "this is a draft" banner must not survive approval — see
        # `services/export.py::strip_draft_status_banner`.
        original = f.payload.get("markdown")
        stripped = strip_draft_status_banner(original)
        if stripped != original:
            # Keep what was removed so the change is auditable and reversible.
            f.payload = {
                **f.payload,
                "markdown": stripped,
                "stripped_draft_banner": original[: len(original) - len(stripped)].strip(),
            }
    if action == "approve" and f.schema_slug == "package_map":
        # Recorded in the SAME commit as the approval, so there is never a moment
        # when an approved map shows no packaging state: `package-retry` refuses
        # while this says "running", which keeps a second attempt from racing
        # (and cleaning up after) the first.
        f.payload = {**f.payload, "package": _package_running(queued=True)}
    await db.commit()
    # Approving a `connected_write` finding is the trigger for the actual
    # SharePoint upload — `propose_connected_write` (engine/tools.py) never
    # touches Graph itself, only this does, and only once the status flip
    # above has already committed. A rejected finding is never uploaded.
    if action == "approve" and slug == "connected_write":
        await _upload_connected_write(db, f, workspace_id, actor_user_id=approver_id)
    # Approving a `package_map` finding runs the deterministic packager over the
    # approved page map (`propose_package_map` itself packages nothing). It can
    # take minutes, so the request returns now, with the `running` record the
    # commit above already holds, and the packager runs in a background task on
    # its own session. Outcome recorded in `payload["package"]`, which the
    # Approvals page polls; retryable via `package-retry`.
    if action == "approve" and slug == "package_map":
        _start_packaging(fid, approver_user_id=approver_id)
    # A human just said whether this output was right, which is the strongest
    # signal tret has about the model that produced it — re-score the run behind
    # it so routing can learn from the verdict. After the commit, deliberately:
    # the approval is the thing that must succeed, and outcome bookkeeping is
    # rebuildable (`tret outcomes backfill`). It never raises.
    if not auto:
        await record_outcome_for_finding(db, fid)
    # Tell anyone who listens (a Teams card that is still showing buttons). After
    # the commit, for every caller: the app route, the batch route, auto and cards.
    notifications.emit("finding.decided", workspace_id=workspace_id, finding_id=fid)
    return {"ok": True, "status": new_status, "approver": approver_name, "purpose": purpose}


async def _render_write_bytes(
    db: AsyncSession, project_id: uuid.UUID, payload: dict, source: dict
) -> tuple[bytes, str]:
    """The bytes + content_type for a `connected_write` finding's payload
    `source`. Raises `ValueError` for anything that keeps the upload from
    happening — an unrecognized source kind, a deliverable with nothing
    approved to render, or WeasyPrint being unavailable for a `pdf` deliverable
    — so `_upload_connected_write`'s single except clause can record all three
    the same way it records a `ConnectionWriteError`.
    """
    if source.get("kind") == "inline":
        content = source.get("content") or ""
        return content.encode("utf-8"), payload.get("content_type") or "application/octet-stream"
    if source.get("kind") == "deliverable":
        from tret.services.export import DeliverableEmpty, PdfUnavailable, render_deliverable_bytes

        slug = source.get("slug")
        try:
            return await render_deliverable_bytes(
                db,
                project_id,
                slug,
                source.get("format") or "markdown",
                # Older proposals carry no theme: render them exactly as before.
                **({"theme": source["theme"]} if source.get("theme") else {}),
            )
        except DeliverableEmpty as e:
            raise ValueError(f"No approved sections exist for deliverable '{slug}'.") from e
        except PdfUnavailable as e:
            raise ValueError(
                "PDF rendering unavailable: WeasyPrint's native libraries are missing in "
                f"this environment ({e})."
            ) from e
    if source.get("kind") == "document":
        # A stored Document uploaded unchanged. The bytes are re-read from disk
        # NOW and must hash to the sha256 recorded at proposal time (the one
        # the approver was shown) — a file swapped, truncated or re-captured
        # in between fails the upload instead of shipping different bytes.
        expected = payload.get("content_sha256")
        raw_path = await _stored_document_path(db, project_id, source)
        try:
            data = await asyncio.to_thread(raw_path.read_bytes)
        except OSError as e:
            raise ValueError(f"The stored file could not be read: {type(e).__name__}.") from e
        if not expected or hashlib.sha256(data).hexdigest() != expected:
            raise ValueError(
                "The stored file no longer matches the SHA-256 that was approved; "
                "nothing was uploaded."
            )
        return data, payload.get("content_type") or source.get("content_type") or "application/octet-stream"
    raise ValueError(f"Unknown write source kind '{source.get('kind')}'")


async def _stored_document_path(db: AsyncSession, project_id: uuid.UUID, source: dict) -> Path:
    try:
        document_id = uuid.UUID(str(source.get("document_id")))
    except ValueError as e:
        raise ValueError("The approved proposal names no valid document.") from e
    doc = await db.get(Document, document_id)
    if doc is None or doc.project_id != project_id or not doc.storage_path:
        raise ValueError("The document behind this proposal no longer exists.")
    try:
        path = await document_local_path(doc, get_settings())
    except FileNotFoundError:
        raise ValueError("The stored file for this document is missing; nothing was uploaded.") from None
    if not path.is_file():
        raise ValueError("The stored file for this document is missing; nothing was uploaded.")
    return path


async def _upload_connected_write(
    db: AsyncSession, finding: Finding, workspace_id: uuid.UUID, *, actor_user_id: uuid.UUID
) -> None:
    """Perform the SharePoint upload behind an approved `connected_write`
    finding, recording the outcome into its payload either way. Never raises:
    approval has already committed by the time this runs, and a failed upload
    is a recorded fact about the finding, not a reason to fail the request
    that approved it (retry it via `upload-retry` instead).
    """
    payload = dict(finding.payload)
    source = payload.get("source") or {}
    status_, item_id, web_url, uploaded_at, error = "failed", None, None, None, None
    saved_path = uploaded_sha = uploaded_bytes = None
    audit: dict | None = None
    try:
        data, content_type = await _render_write_bytes(db, finding.project_id, payload, source)
        # Inline content was hashed at proposal time (`content_sha256`); a
        # deliverable-sourced write has none (rendered fresh at approval, so
        # there is nothing fixed to have drifted from). Recomputing here for
        # the inline case catches a payload tampered with between proposal
        # and approval — never uploads bytes that no longer match what was
        # actually approved.
        expected_sha256 = payload.get("content_sha256")
        if source.get("kind") == "inline" and expected_sha256:
            if hashlib.sha256(data).hexdigest() != expected_sha256:
                raise ValueError(
                    "Content hash mismatch; the proposal was altered after it was made."
                )
        # A stored document is usually part of a package whose manifest names its
        # files, so a taken name fails (UploadConflictError, recorded below)
        # instead of landing as "siemens 1.pdf" next to a manifest saying
        # "siemens.pdf". Inline and deliverable writes keep the rename default.
        # Cohort proposals are create-only for every source kind (`payload["conflict"]`,
        # R02); a session-folder target travels in the payload because it exists only
        # in its conversation, not in the workspace's output-folder list.
        extra: dict = {}
        if source.get("kind") == "document" or payload.get("conflict") == "fail":
            extra["conflict"] = "fail"
        if isinstance(payload.get("target_resolved"), dict):
            extra["target"] = connections_service.write_target_from_dict(payload["target_resolved"])
        result = await connections_service.upload_connected_file(
            db,
            workspace_id=workspace_id,
            target_slug=payload.get("target_slug"),
            filename=payload.get("filename"),
            data=data,
            content_type=content_type,
            actor_user_id=actor_user_id,
            actor_run_id=finding.run_id,
            **extra,
        )
        status_ = "uploaded"
        item_id, web_url = result.item_id, result.web_url
        uploaded_at = datetime.now(timezone.utc).isoformat()
        # R02: the hash of the bytes that actually went up, for every source kind
        # (inline and document carry one from proposal time; a deliverable is
        # rendered only now).
        saved_path, uploaded_bytes = result.path, len(data)
        uploaded_sha = hashlib.sha256(data).hexdigest()
        audit = await _upload_audit_sidecar(
            db, finding, result, data_sha=uploaded_sha, data_len=len(data),
            workspace_id=workspace_id, actor_user_id=actor_user_id, target=extra.get("target"),
        )
    except (
        connections_service.ConnectionWriteError,
        connections_service.ConnectionUnavailable,
        ValueError,
    ) as e:
        error = getattr(e, "reason", None) or str(e)
    except Exception as e:  # noqa: BLE001 - the upload must never break approval
        error = f"Unexpected error: {type(e).__name__}: {e}"
    payload["upload"] = {
        "status": status_,
        "item_id": item_id,
        "web_url": web_url,
        "uploaded_at": uploaded_at,
        "error": error,
        "approver_id": str(actor_user_id),
        "path": saved_path,
        "sha256": uploaded_sha,
        "bytes": uploaded_bytes,
    }
    if audit is not None:
        payload["audit"] = audit
    if uploaded_sha and not payload.get("content_sha256"):
        payload["content_sha256"] = uploaded_sha
    finding.payload = payload  # a new dict, so SQLAlchemy sees the JSONB change
    await db.commit()


async def _upload_audit_sidecar(
    db: AsyncSession,
    finding: Finding,
    result,
    *,
    data_sha: str,
    data_len: int,
    workspace_id: uuid.UUID,
    actor_user_id: uuid.UUID,
    target,
) -> dict:
    """Upload `<saved file>.audit.json` next to the file `result` describes (R24),
    create-only, into the same target. Never raises: the saved file already
    counts as uploaded, so a failure here is recorded as `{"error": ...}` on the
    finding's `payload["audit"]` and nothing else."""
    from tret.services import deliverable_audit

    # Relative to the target's tret/ folder, like the main file: same sub-folder,
    # and the name Graph actually gave the file (a rename can differ from the ask).
    relative_dir = connections_service.split_upload_path((finding.payload or {}).get("filename") or "")[0]
    name = deliverable_audit.audit_filename(f"{relative_dir}/{result.name}" if relative_dir else result.name)
    record: dict = {"filename": name, "sha256": None, "web_url": None, "path": None, "error": None}
    try:
        audit = await deliverable_audit.build_audit(
            db,
            finding=finding,
            saved_path=result.path,
            filename=result.name,
            sha256=data_sha,
            byte_size=data_len,
            actor_user_id=actor_user_id,
        )
        body = deliverable_audit.audit_bytes(audit)
        extra = {"target": target} if target is not None else {}
        side = await connections_service.upload_connected_file(
            db,
            workspace_id=workspace_id,
            target_slug=(finding.payload or {}).get("target_slug"),
            filename=name,
            data=body,
            content_type="application/json",
            actor_user_id=actor_user_id,
            actor_run_id=finding.run_id,
            conflict="fail",
            **extra,
        )
        record.update(sha256=hashlib.sha256(body).hexdigest(), web_url=side.web_url, path=side.path)
    except (
        connections_service.ConnectionWriteError,
        connections_service.ConnectionUnavailable,
        ValueError,
    ) as e:
        record["error"] = getattr(e, "reason", None) or str(e)
    except Exception as e:  # noqa: BLE001 - the sidecar must never undo a saved file
        record["error"] = f"Unexpected error: {type(e).__name__}: {e}"
    return record


def _package_running(*, queued: bool = False) -> dict:
    """The in-progress record. `queued` is True until the background task gets a
    packaging slot; `started_at` is re-stamped then, so the stale-takeover clock
    measures packaging time and not time spent waiting in the queue."""
    return {
        "status": "running",
        "queued": queued,
        "started_at": datetime.now(timezone.utc).isoformat(),
    }


def _get_packaging_semaphore() -> asyncio.Semaphore:
    global _packaging_semaphore
    loop = asyncio.get_running_loop()
    if _packaging_semaphore is None or _packaging_semaphore[0] is not loop:
        _packaging_semaphore = (loop, asyncio.Semaphore(PACKAGING_MAX_CONCURRENT))
    return _packaging_semaphore[1]


def _start_packaging(finding_id: uuid.UUID, *, approver_user_id: uuid.UUID) -> asyncio.Task:
    """Launch the background packaging task for an approved `package_map`
    finding whose `running` record is already committed. Registered so it is not
    garbage-collected and so shutdown can drain it."""
    _packaging_active.add(finding_id)
    task = asyncio.create_task(_packaging_task(finding_id, approver_user_id))
    _packaging_tasks.add(task)
    task.add_done_callback(_packaging_tasks.discard)
    return task


async def _set_package_state(finding_id: uuid.UUID, *, queued: bool) -> bool:
    """Flip `queued` (and re-stamp `started_at` once running) on the finding's
    `running` record through a short-lived session. False if the finding no
    longer carries a `running` record (taken over, or gone): the task then has
    nothing to do."""
    async with get_session_factory()() as db:
        f = await db.get(Finding, finding_id)
        package = (f.payload or {}).get("package") if f is not None else None
        if package is None or package.get("status") != "running":
            return False
        updated = {**package, "queued": queued}
        if not queued:
            updated["started_at"] = datetime.now(timezone.utc).isoformat()
        f.payload = {**f.payload, "package": updated}
        await db.commit()
        return True


async def _packaging_task(finding_id: uuid.UUID, approver_user_id: uuid.UUID) -> None:
    """Body of one background packaging task. Never raises: a failure is a
    recorded fact on the finding, and a task the process kills before it finishes
    leaves the `running` record for the stale-takeover retry."""
    log.info("packaging queued for finding %s", finding_id)
    try:
        async with _get_packaging_semaphore():
            if not await _set_package_state(finding_id, queued=False):
                log.warning("packaging skipped for finding %s: no running record", finding_id)
                return
            log.info("packaging started for finding %s", finding_id)
            # Its own session: the request's is closed the moment the response
            # is sent, and this one may outlive it by minutes.
            async with get_session_factory()() as db:
                f = await db.get(Finding, finding_id)
                if f is None:
                    log.warning("packaging skipped for finding %s: finding is gone", finding_id)
                    return
                await _package_approved_map(db, f, approver_user_id=approver_user_id)
            log.info("packaging finished for finding %s", finding_id)
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001 - a background task has no caller to raise to
        log.exception("packaging task crashed for finding %s", finding_id)
        await _record_task_crash(finding_id, approver_user_id, e)
    finally:
        _packaging_active.discard(finding_id)
    # A collection run tracks this finding's target through packaging and the
    # SharePoint upload that follows it (services/collections.py); it decides
    # whether the finding belongs to one. Only logs: the package record above is
    # already committed either way.
    try:
        from tret.services import collections as collections_service

        await collections_service.notify_package_finished(
            finding_id, session_factory=get_session_factory
        )
    except Exception:  # noqa: BLE001 - collection bookkeeping is best effort
        log.warning("collection update after packaging failed for finding %s", finding_id, exc_info=True)


async def _record_task_crash(
    finding_id: uuid.UUID, approver_user_id: uuid.UUID, error: BaseException
) -> None:
    """An exception escaped the packaging task (a DB error on the final commit, or
    on the queued flip). `_package_approved_map` records its own failures, so this
    is the backstop: through a fresh session, and only if the finding still says
    "running", write a `failed` record so the UI never sits on "Packaging…" until
    the stale window. Never raises: if the database is still down there is nothing
    more to do, and the stale takeover covers it."""
    try:
        async with get_session_factory()() as db:
            f = await db.get(Finding, finding_id)
            package = (f.payload or {}).get("package") if f is not None else None
            if package is None or package.get("status") != "running":
                return
            failed = _package_failed(
                f"packaging task crashed: {type(error).__name__}: {error}",
                approver_user_id=approver_user_id,
                started=time.monotonic(),
            )
            f.payload = {**f.payload, "package": failed}
            await db.commit()
    except Exception:  # noqa: BLE001 - best effort by design
        log.exception("could not record the packaging crash for finding %s", finding_id)


async def sweep_orphaned_packaging(db: AsyncSession) -> int:
    """Boot sweep: fail every `package_map` finding a prior process left at
    `package.status == "running"` (queued or mid-packaging). On this
    single-instance deployment nothing else could still be running them, so the
    Approvals page should say so now rather than after the stale window. Returns
    how many were swept; `package-retry` accepts the `failed` records.

    The `running` test is done in Python, one SELECT of the `package_map`
    findings and one commit, because the payload is JSONB on Postgres and JSON on
    the SQLite the tests use. Must only run when this process holds the instance
    lock (`main.py`'s lifespan), or it would fail a live instance's packaging."""
    rows = (
        (await db.execute(select(Finding).where(Finding.schema_slug == "package_map")))
        .scalars()
        .all()
    )
    swept = 0
    for f in rows:
        package = (f.payload or {}).get("package")
        if isinstance(package, dict) and package.get("status") == "running":
            failed = _package_failed(
                PACKAGING_ORPHAN_ERROR, approver_user_id=None, started=time.monotonic()
            )
            f.payload = {**f.payload, "package": failed}
            swept += 1
    if swept:
        await db.commit()
        log.warning("boot sweep: %d package_map finding(s) left 'running' marked failed", swept)
    return swept


async def drain_packaging_tasks(deadline_seconds: float) -> bool:
    """Wait up to `deadline_seconds` for every in-flight packaging task to finish.
    True when none are left. Never cancels one: a task still running when the
    window closes keeps its `running` record, which `package-retry` takes over
    once the deadline plus grace has passed."""
    pending = {t for t in _packaging_tasks if not t.done()}
    if pending:
        await asyncio.wait(pending, timeout=deadline_seconds)
    return not any(not t.done() for t in _packaging_tasks)


def _package_run_is_stale(package: dict) -> bool:
    """True when a "running" record is old enough to be a dead worker's."""
    try:
        started_at = datetime.fromisoformat(str(package.get("started_at")))
    except ValueError:
        return True  # no usable start time: nothing says it is alive
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - started_at).total_seconds()
    return age > PACKAGING_TIMEOUT_SECONDS + PACKAGING_STALE_GRACE_SECONDS


def _package_failed(error: str, *, approver_user_id: uuid.UUID | None, started: float) -> dict:
    return {
        "status": "failed",
        "packaged_at": datetime.now(timezone.utc).isoformat(),
        "approver_id": str(approver_user_id) if approver_user_id is not None else None,
        "error": error,
        "documents": [],
        "retained_sha256": None,
        "retained_page_count": None,
        "source_page_count": None,
        "text_mode": None,
        "poppler_version": None,
        "wall_seconds": round(time.monotonic() - started, 3),
        "parser_warning_count": None,
        "limitations": [],
    }


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


async def _package_approved_map(
    db: AsyncSession, finding: Finding, *, approver_user_id: uuid.UUID
) -> None:
    """Run the deterministic packager for an approved `package_map` finding and
    record the outcome in `payload["package"]`. Never raises: approval has
    already committed, and a failed packaging run is a recorded fact about the
    finding (retry it via `package-retry`), not a reason to fail the request.

    The packager executes the reviewed map and nothing else. Before it does, the
    source file is re-hashed against the SHA-256 the reviewer was shown, so pages
    chosen against one set of bytes are never applied to another. On any failure
    no Document rows are kept, and a package this attempt published but could not
    register is removed.
    """
    started = time.monotonic()
    payload = dict(finding.payload)
    published = False  # True once THIS attempt's run_packaging has returned
    pinned_source: tuple[object, Path] | None = None  # (store, path) kept out of cache eviction
    pinned_dir: tuple[object, Path] | None = None  # the working directory, pinned the same way
    put_keys: list[str] = []  # objects THIS attempt put in the store, for debris cleanup
    pf_keys: dict[Path, str] = {}
    out_dir: Path | None = None
    result: dict
    try:
        source = payload.get("source") or {}
        raw_map = payload.get("map") or {}
        try:
            source_id = uuid.UUID(str(source.get("document_id")))
        except ValueError as e:
            raise ValueError("The approved map names no valid source document.") from e
        src_doc = await db.get(Document, source_id)
        if src_doc is None or src_doc.project_id != finding.project_id or not src_doc.storage_path:
            raise ValueError("The source document behind this map no longer exists in this project.")
        settings = get_settings()
        store = get_store(settings)
        try:
            source_path = await document_local_path(src_doc, settings)
        except FileNotFoundError:
            raise ValueError("The stored source file is missing; nothing was packaged.") from None
        if not source_path.is_file():
            raise ValueError("The stored source file is missing; nothing was packaged.")
        # A packaging run reads the source for minutes (up to PACKAGING_TIMEOUT_SECONDS);
        # on s3 it is a cache file and must not be evicted underneath the subprocesses.
        store.pin(source_path)
        pinned_source = (store, source_path)
        expected = source.get("sha256")
        actual = await asyncio.to_thread(_hash_file, source_path)
        if not expected or actual != expected:
            raise ValueError(
                "source bytes changed since the map was reviewed; recapture and re-review"
            )

        # The packager writes real files. On the local backend this directory IS
        # `storage_dir/packages/<id>`; on s3 it is the cache's copy, and each output is
        # uploaded below once the packager has returned.
        try:
            target_dir = store.staging_dir(f"packages/{finding.id}")
        except ValueError:
            raise ValueError("The package directory is outside storage; nothing was packaged.") from None
        # Working files stay out of cache eviction while this run lasts; afterwards the
        # directory is ordinary cache (the bucket holds every output).
        store.pin(target_dir)
        pinned_dir = (store, target_dir)
        # Off the local backend the staging copy can be evicted while the bucket still
        # holds the evidence, so the registered-package check cannot hinge on the directory.
        if target_dir.exists() or store.backend != "local":
            # The packager refuses to overwrite evidence. A directory with
            # registered package Documents is evidence; one without is the debris
            # of an attempt that died before registering anything (the "running"
            # guard in package-retry means no live attempt can own it), and would
            # otherwise make every retry fail until someone cleared it by hand.
            registered = (
                (
                    await db.execute(
                        select(Document)
                        .options(load_only(Document.id, Document.meta))
                        .where(
                            Document.project_id == finding.project_id,
                            Document.source_kind == "package",
                        )
                    )
                )
                .scalars()
                .all()
            )
            if any((d.meta or {}).get("package_finding_id") == str(finding.id) for d in registered):
                raise ValueError("A package directory already exists for this finding; nothing was packaged.")
            if target_dir.exists():
                log.warning(
                    "removing unregistered package directory %s left by an earlier attempt at finding %s",
                    target_dir,
                    finding.id,
                )
                await asyncio.to_thread(shutil.rmtree, target_dir, True)
        out_dir = target_dir
        keep = raw_map.get("keep_ranges")
        mapping = packaging_service.PackageMap(
            title=raw_map.get("title") or "",
            role=raw_map.get("role") or "",
            scope=raw_map.get("scope") or "",
            keep_ranges=None if keep is None else tuple(tuple(r) for r in keep),
            review_note=raw_map.get("review_note") or "",
            incorporations=tuple(raw_map.get("incorporations") or ()),
            exclusions=tuple(raw_map.get("exclusions") or ()),
            ocr=raw_map.get("ocr") or "off",
            # Absent on every PDF map; a filing map (ESEF package) says what it counts.
            unit=raw_map.get("unit") or "pdf_page",
        )
        output = await asyncio.to_thread(
            packaging_service.run_packaging,
            source_path,
            mapping,
            out_dir,
            stem=payload.get("stem"),
            source_meta=source,
            deadline_seconds=PACKAGING_TIMEOUT_SECONDS,
        )
        published = True
        for pf in output.files:
            try:
                name = pf.path.resolve().relative_to(target_dir).as_posix()
            except ValueError:
                name = pf.path.name
            pf_key = package_key(finding.id, name)
            await store.put(pf_key, pf.path, content_type=pf.content_type)
            put_keys.append(pf_key)
            pf_keys[pf.path] = pf_key

        meta_common = {
            "provenance": "package",
            "package_finding_id": str(finding.id),
            "source_document_id": str(src_doc.id),
            "source_sha256": output.source_sha256,
            "retained_sha256": output.retained_sha256,
            "text_mode": output.text_mode,
            "stem": payload.get("stem"),
            "title": mapping.title,
            "role": mapping.role,
            "scope": mapping.scope,
            "keep_ranges": raw_map.get("keep_ranges"),
        }
        if mapping.unit != "pdf_page":
            meta_common["unit"] = mapping.unit
        # Build every row first and add them together, so a file that fails to
        # ingest leaves nothing in the session to undo.
        docs: list[tuple[packaging_service.PackageFile, Document]] = []
        for pf in output.files:
            data = await asyncio.to_thread(pf.path.read_bytes)
            doc = await ingest_document(
                project_id=finding.project_id,
                filename=pf.filename,
                content_type=pf.content_type,
                storage_path=await store.local_path(pf_keys[pf.path]),
                storage_key=pf_keys[pf.path],
                sha256=pf.sha256,
                byte_size=pf.byte_size,
                data=data,
                uploaded_by=None,
                source_kind="package",
                meta_extra={**meta_common, "package_role": pf.role},
                # The text of a filing package is in its .layout.md; reading the HTML
                # as well would index every unit twice. Kept as a stored file only.
                extract=pf.role != "extract_html",
            )
            docs.append((pf, doc))
        for _, doc in docs:
            db.add(doc)
        await db.flush()
        recorded = [
            {
                "role": pf.role,
                "document_id": str(doc.id),
                "filename": pf.filename,
                "sha256": pf.sha256,
                "byte_size": pf.byte_size,
                "content_type": pf.content_type,
            }
            for pf, doc in docs
        ]
        result = {
            "status": "packaged",
            "packaged_at": datetime.now(timezone.utc).isoformat(),
            "approver_id": str(approver_user_id),
            "error": None,
            "documents": recorded,
            "retained_sha256": output.retained_sha256,
            "retained_page_count": output.retained_page_count,
            "source_page_count": output.source_page_count,
            "text_mode": output.text_mode,
            "poppler_version": output.poppler_version,
            "wall_seconds": output.wall_seconds,
            "parser_warning_count": output.parser_warning_count,
            "limitations": list(output.record.get("limitations") or []),
        }
    except (packaging_service.PackageMapError, packaging_service.PackagingError, ValueError) as e:
        result = _package_failed(str(e), approver_user_id=approver_user_id, started=started)
    except Exception as e:  # noqa: BLE001 - packaging must never break approval
        log.warning("packaging failed for finding %s: %s", finding.id, e, exc_info=True)
        with contextlib.suppress(Exception):
            await db.rollback()  # a failed flush leaves the session unusable
        result = _package_failed(
            f"Unexpected error: {type(e).__name__}: {e}", approver_user_id=approver_user_id, started=started
        )
    finally:
        # A finally so a cancelled run (CancelledError) releases its pins too.
        if pinned_source is not None:
            pinned_source[0].unpin(pinned_source[1])  # type: ignore[attr-defined]
        if pinned_dir is not None:
            pinned_dir[0].unpin(pinned_dir[1])  # type: ignore[attr-defined]
    if result["status"] == "failed" and published and out_dir is not None:
        # The runner leaves nothing behind when it fails or is killed, so there is
        # nothing to clean up for those. This is only for a package THIS attempt
        # published whose files then could not be registered. Gated on `published`
        # so an attempt that failed earlier never deletes a directory it did not
        # create.
        await asyncio.to_thread(shutil.rmtree, out_dir, True)
        for stale in put_keys:
            with contextlib.suppress(Exception):
                await store.delete(stale)
    payload["package"] = result
    finding.payload = payload  # a new dict, so SQLAlchemy sees the JSONB change
    await db.commit()


@router.post("/findings/{finding_id}/upload-retry")
async def retry_finding_upload(
    finding_id: uuid.UUID,
    user: User = Depends(current_user),
    ctx: WorkspaceContext = Depends(require_workspace_approver),
    db: AsyncSession = Depends(get_db),
):
    """Re-run the upload behind an approved `connected_write` finding whose
    first attempt failed (a transient Graph error, a connection that has
    since been reconnected) — or whose outcome was never recorded at all:
    `payload["upload"]` is `None`/missing when the process died between the
    approval's status commit and `_upload_connected_write`'s own commit, and
    that finding would otherwise be stuck forever, since nothing else ever
    retries it. Retry accepts either. Only a finding whose upload is known
    to have succeeded (`status == "uploaded"`) has nothing to retry.

    Because `upload_connected_file` never overwrites (Graph's own `rename`
    conflict behaviour is create-only — see that module), retrying an
    upload that actually went through but was never recorded creates a
    *second*, renamed file rather than overwriting or deduplicating the
    first. There is no way to tell "never ran" apart from "ran and the
    record was lost" from here, so that duplicate is an accepted cost of
    recovering an unobserved outcome, not a bug in this endpoint.
    """
    # Locked for the length of the retry, same reasoning as decide_finding's
    # own lock: two concurrent retries of the same finding must not both
    # read 'failed'/None and both upload — the second must see the first's
    # committed result instead.
    f = await db.get(Finding, finding_id, with_for_update=True)
    if f is None or await project_in_workspace(db, f.project_id, ctx.id) is None:
        raise HTTPException(404, "Finding not found")
    if f.schema_slug != "connected_write":
        raise HTTPException(409, "Only connected_write findings support upload-retry")
    if f.status != "approved":
        raise HTTPException(409, f"Finding is '{f.status}', not 'approved'")
    upload = (f.payload or {}).get("upload")
    if upload is not None and upload.get("status") != "failed":
        raise HTTPException(409, "This finding's upload has not failed; nothing to retry")
    await _upload_connected_write(db, f, ctx.id, actor_user_id=user.id)
    return _finding_out(f)


@router.post("/findings/{finding_id}/package-retry")
async def retry_finding_package(
    finding_id: uuid.UUID,
    user: User = Depends(current_user),
    ctx: WorkspaceContext = Depends(require_workspace_approver),
    db: AsyncSession = Depends(get_db),
):
    """Re-run the packager for an approved `package_map` finding whose first
    attempt failed (source bytes changed and were restored, a timeout, a missing
    Poppler binary mid-deploy). Only a failed package is retried: a packaged one
    already has Documents, and packages are evidence that is never overwritten.
    A "running" record (queued or packaging) blocks a retry until it is older
    than the packaging deadline plus a minute (a crashed worker). Like approval,
    this returns as soon as the `running` record is committed; packaging runs in
    the background.
    """
    # Locked for the length of the retry, same reasoning as upload-retry: two
    # concurrent retries must not both read 'failed' and both package.
    f = await db.get(Finding, finding_id, with_for_update=True)
    if f is None or await project_in_workspace(db, f.project_id, ctx.id) is None:
        raise HTTPException(404, "Finding not found")
    if f.schema_slug != "package_map":
        raise HTTPException(409, "Only package_map findings support package-retry")
    if f.status != "approved":
        raise HTTPException(409, f"Finding is '{f.status}', not 'approved'")
    # A missing record (the process died between the approval commit and the
    # packager's own commit) is retried too, exactly as upload-retry does.
    package = (f.payload or {}).get("package")
    if package is not None and package.get("status") == "running":
        if f.id in _packaging_active or not _package_run_is_stale(package):
            raise HTTPException(409, "Packaging is still running for this finding; try again when it finishes")
        # A worker that died mid-run: take over.
    elif package is not None and package.get("status") != "failed":
        raise HTTPException(409, "This finding's package has not failed; nothing to retry")
    # Claim the finding before the long part and release the row lock, so a
    # concurrent retry sees "running" and gets its 409 instead of racing us.
    f.payload = {**f.payload, "package": _package_running(queued=True)}
    await db.commit()
    _start_packaging(f.id, approver_user_id=user.id)
    return _finding_out(f)


@router.get("/deliverables")
async def list_deliverables(
    user: User = Depends(current_user),
    ctx: WorkspaceContext = Depends(current_workspace),
    db: AsyncSession = Depends(get_db),
):
    """Deliverables = draft_section findings grouped by subject.deliverable,
    latest finding per section winning (same rule as assembly)."""
    project = await current_project(db, ctx.id)
    if project is None:
        return []
    findings = (
        (
            await db.execute(
                select(Finding)
                .where(
                    # Same project as the export resolves — see api.workspace.current_project.
                    Finding.project_id == project.id,
                    Finding.schema_slug == "draft_section",
                )
                .order_by(Finding.created_at)
            )
        )
        .scalars()
        .all()
    )
    groups: dict[str, dict] = {}
    for f in findings:
        slug = f.subject.get("deliverable", "untitled")
        section = f.subject.get("section", "untitled")
        g = groups.setdefault(slug, {"slug": slug, "sections": {}, "updated_at": None})
        g["sections"][section] = {
            "section": section,
            "status": f.status,
            "finding_id": str(f.id),
            "updated_at": f.created_at.isoformat() if f.created_at else None,
        }
        g["updated_at"] = f.created_at.isoformat() if f.created_at else g["updated_at"]
    out = []
    for g in groups.values():
        sections = list(g["sections"].values())
        out.append(
            {
                "slug": g["slug"],
                "sections": sections,
                "approved_count": sum(1 for s in sections if s["status"] == "approved"),
                "draft_count": sum(1 for s in sections if s["status"] == "draft"),
                "updated_at": g["updated_at"],
            }
        )
    out.sort(key=lambda d: d["updated_at"] or "", reverse=True)
    return out


# Export formats the human route serves, with their download extension.
_EXPORT_FORMAT_EXTENSION = {
    "markdown": "md",
    "html": "html",
    "pdf": "pdf",
    "docx": "docx",
    "pptx": "pptx",
}


def _content_disposition(slug: str, extension: str) -> str:
    """An attachment header for a model-chosen slug: an ASCII-safe fallback
    `filename` (only [A-Za-z0-9._-], so no quote or CR/LF can add header
    parameters or split the header) plus an RFC 5987 `filename*` carrying the
    real name percent-encoded."""
    fallback = re.sub(r"[^A-Za-z0-9._-]", "-", slug)[:120]
    if not fallback.strip("-._"):
        fallback = "deliverable"
    printable = re.sub(r"[\x00-\x1f\x7f]", "-", slug).strip() or "deliverable"
    encoded = quote(f"{printable}.{extension}", safe="", encoding="utf-8", errors="replace")
    return f"attachment; filename=\"{fallback}.{extension}\"; filename*=UTF-8''{encoded}"


@router.get("/deliverables/{deliverable_slug}/export")
async def export_deliverable(
    deliverable_slug: str,
    format: str = "markdown",
    include_draft: bool = False,
    theme: str | None = None,
    accent: str | None = None,
    user: User = Depends(current_user),
    ctx: WorkspaceContext = Depends(current_workspace),
    db: AsyncSession = Depends(get_db),
):
    from fastapi.responses import HTMLResponse, PlainTextResponse, Response

    from tret.services.export import (
        DeliverableEmpty,
        ExportOptionError,
        PdfUnavailable,
        RendererUnavailable,
        assemble_deliverable,
        render_deliverable_bytes,
    )

    if format != "json" and format not in _EXPORT_FORMAT_EXTENSION:
        raise HTTPException(422, "format must be markdown|html|json|pdf|docx|pptx")
    resolved_theme = (
        theme
        if theme is not None
        else default_export_theme(ctx.workspace.settings, get_settings().edition)
    )
    project = await current_project(db, ctx.id)
    if project is None:
        raise HTTPException(404, "No approved sections exist for this deliverable")
    if format == "json":
        result = await assemble_deliverable(db, project.id, deliverable_slug, include_draft)
        if not result["sections"]:
            raise HTTPException(404, "No approved sections exist for this deliverable")
        return result
    try:
        data, content_type = await render_deliverable_bytes(
            db,
            project.id,
            deliverable_slug,
            format,
            include_draft,
            theme=resolved_theme,
            accent=accent,
            subtitle=ctx.workspace.name,
        )
    except DeliverableEmpty:
        raise HTTPException(404, "No approved sections exist for this deliverable")
    except ExportOptionError as e:
        # Unknown theme / malformed accent / unsupported format.
        raise HTTPException(422, str(e))
    except RendererUnavailable as e:
        raise HTTPException(501, str(e))
    except ValueError:
        # Not a caller mistake: log the detail, answer without it.
        log.exception("deliverable export failed (slug=%r, format=%s)", deliverable_slug, format)
        raise HTTPException(500, "Export failed")
    except PdfUnavailable as e:
        raise HTTPException(
            501,
            "PDF rendering unavailable: WeasyPrint's native libraries are missing "
            f"in this environment ({e}). The Docker image includes them; for local "
            "dev install pango (e.g. `brew install pango`).",
        )
    if format == "html":
        # The body is rendered from model-authored markdown. It is sanitized at
        # render time (services/html_sanitize), and these headers are the second
        # layer: a sandboxed, script-and-fetch-free context on an origin that
        # holds the reviewer's session, so a future renderer regression cannot
        # turn a drafted section into same-origin script or a tracking beacon.
        return HTMLResponse(
            data.decode("utf-8"),
            headers={
                # `frame-ancestors 'none'` is explicit because this route's own CSP
                # replaces the middleware's, and the middleware's `X-Frame-Options:
                # DENY` is dropped when `TRET_FRAME_ANCESTORS` lets a host (Teams)
                # embed the app — the export must stay unframeable either way.
                "Content-Security-Policy": (
                    "sandbox; default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"
                ),
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
            },
        )
    if format in ("pdf", "docx", "pptx"):
        return Response(
            data,
            media_type=content_type,
            headers={
                "Content-Disposition": _content_disposition(
                    deliverable_slug, _EXPORT_FORMAT_EXTENSION[format]
                )
            },
        )
    return PlainTextResponse(data.decode("utf-8"), media_type="text/markdown")


class PublishDeliverableBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_slug: str
    filename: str
    format: str  # markdown | html | pdf


@router.post("/deliverables/{deliverable_slug}/publish")
async def publish_deliverable(
    deliverable_slug: str,
    body: PublishDeliverableBody,
    user: User = Depends(current_user),
    ctx: WorkspaceContext = Depends(require_workspace_approver),
    db: AsyncSession = Depends(get_db),
):
    """The human route for writing a deliverable to a connected write target
    directly — no `connected_write` finding, no approval step of its own: the
    approver role required to call this endpoint at all *is* the blessing.
    Shares its rendering with `GET .../export` and with the approved-finding
    upload path via `services.export.render_deliverable_bytes`. Always
    approved-only content: unlike `GET .../export`'s own preview, there is
    no `include_draft` here — this route ships something, and what ships
    must never be an unapproved draft.
    """
    from tret.services.export import DeliverableEmpty, PdfUnavailable, render_deliverable_bytes

    if body.format not in ("markdown", "html", "pdf"):
        raise HTTPException(422, "format must be markdown|html|pdf")
    project = await current_project(db, ctx.id)
    if project is None:
        raise HTTPException(404, "No approved sections exist for this deliverable")
    try:
        data, content_type = await render_deliverable_bytes(
            db, project.id, deliverable_slug, body.format
        )
    except DeliverableEmpty:
        raise HTTPException(404, "No approved sections exist for this deliverable")
    except PdfUnavailable as e:
        raise HTTPException(
            501,
            "PDF rendering unavailable: WeasyPrint's native libraries are missing "
            f"in this environment ({e}). The Docker image includes them; for local "
            "dev install pango (e.g. `brew install pango`).",
        )
    try:
        safe_name = connections_service.safe_upload_filename(body.filename)
    except ValueError as e:
        raise HTTPException(400, str(e))
    try:
        result = await connections_service.upload_connected_file(
            db,
            workspace_id=ctx.id,
            target_slug=body.target_slug,
            filename=safe_name,
            data=data,
            content_type=content_type,
            actor_user_id=user.id,
        )
    except (
        connections_service.ConnectionWriteError,
        connections_service.ConnectionUnavailable,
    ) as e:
        # upload_connected_file already flushed the refusal's ConnectionActivity
        # row (an "upload_failed" one) onto this session — commit it now, before
        # raising, so it survives past this request's session close instead of
        # being rolled back along with it (see finding write-up: a refusal that
        # vanishes from the log is as wrong as a success that does).
        await db.commit()
        raise HTTPException(409, e.reason)
    # Same reasoning as the refusal branch above, for the success path: the
    # "upload" ConnectionActivity row upload_connected_file flushed must
    # actually be committed, not silently rolled back when this request's
    # session closes.
    await db.commit()
    return {
        "web_url": result.web_url,
        "item_id": result.item_id,
        "name": result.name,
        "size": result.size,
        "target_slug": result.target_slug,
        "path": result.path,
    }


@router.get("/data-requests")
async def list_data_requests(
    status: str | None = None,
    user: User = Depends(current_user),
    ctx: WorkspaceContext = Depends(current_workspace),
    db: AsyncSession = Depends(get_db),
):
    project = await current_project(db, ctx.id)
    if project is None:
        return []
    q = (
        select(DataRequest)
        .where(DataRequest.project_id == project.id)
        .order_by(DataRequest.created_at.desc())
        .limit(200)
    )
    if status:
        q = q.where(DataRequest.status == status)
    reqs = (await db.execute(q)).scalars().all()
    return [
        {
            "id": str(r.id),
            "run_id": str(r.run_id),
            "subject": r.subject,
            "what_is_missing": r.what_is_missing,
            "why_needed": r.why_needed,
            "status": r.status,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in reqs
    ]


class DataRequestUpdate(BaseModel):
    status: str  # fulfilled | dismissed


@router.post("/data-requests/{request_id}/status")
async def update_data_request(
    request_id: uuid.UUID,
    body: DataRequestUpdate,
    user: User = Depends(current_user),
    ctx: WorkspaceContext = Depends(current_workspace),
    db: AsyncSession = Depends(get_db),
):
    if body.status not in ("fulfilled", "dismissed", "open"):
        raise HTTPException(422, "status must be open|fulfilled|dismissed")
    r = await db.get(DataRequest, request_id)
    if r is None or await project_in_workspace(db, r.project_id, ctx.id) is None:
        raise HTTPException(404, "Data request not found")
    r.status = body.status
    await db.commit()
    return {"ok": True}
