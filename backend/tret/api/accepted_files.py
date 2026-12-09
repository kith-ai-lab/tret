"""Accept a file Tret saved as a source (cohort edition).

A file Tret saved to the member's folder (the `connected_write` finding a chat
save or `propose_connected_write` creates) is marked written-by-Tret, so reads
of it never count as evidence for the number check. A member who has checked
such a file can accept it: `payload["accepted_as_input"] = {"by", "at", "sha256"}` on that
finding, which `engine/tools.py::_written_by_tret` honours in every later
session of the workspace, so its figures count as evidence and `import_table`
(which `_written_by_tret` gates) can load it as a dataset. Un-accepting sets the
key to None; every accept and un-accept is appended to `payload["accepted_history"]`
as `{action, by, at}`, and only the current state is read.

Cohort edition only (404 elsewhere). Workspace-scoped like every finding endpoint:
a finding in another workspace is a 404, never a 403. Any member can read the
state; accepting or un-accepting needs the approver role, the same as saving the file.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from tret.api.auth import current_user
from tret.api.workspace import (
    WorkspaceContext,
    current_workspace,
    project_in_workspace,
    require_workspace_approver,
)
from tret.config import get_settings
from tret.db.engine import get_db
from tret.db.models import Finding, User
from tret.services.edition import resolve_edition

router = APIRouter(prefix="/api/accepted-files", tags=["accepted-files"])

MAX_IDS = 200


def _require_cohort(ctx: WorkspaceContext) -> None:
    if resolve_edition(ctx.workspace.settings, get_settings().edition) != "cohort":
        raise HTTPException(404, "Not found")


def _record(payload: dict, action: str, who: str, at: str) -> dict:
    history = payload.get("accepted_history")
    payload["accepted_history"] = [*(history if isinstance(history, list) else []), {"action": action, "by": who, "at": at}]
    return payload


def _state(finding: Finding) -> dict:
    acc = (finding.payload or {}).get("accepted_as_input")
    acc = acc if isinstance(acc, dict) else None
    return {
        "finding_id": str(finding.id),
        "accepted": acc is not None,
        "accepted_by": acc.get("by") if acc else None,
        "accepted_at": acc.get("at") if acc else None,
    }


async def _saved_finding(db: AsyncSession, finding_id: uuid.UUID, workspace_id: uuid.UUID) -> Finding:
    f = await db.get(Finding, finding_id)
    if (
        f is None
        or f.schema_slug != "connected_write"
        or await project_in_workspace(db, f.project_id, workspace_id) is None
    ):
        raise HTTPException(404, "Saved file not found")
    return f


@router.get("")
async def accepted_states(
    finding_ids: str = Query(..., description="Comma-separated saved-file finding ids"),
    user: User = Depends(current_user),
    ctx: WorkspaceContext = Depends(current_workspace),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Accepted state of several saved files at once (ids not in this workspace are omitted)."""
    out: dict[str, dict] = {}
    for raw in [p for p in finding_ids.split(",") if p.strip()][:MAX_IDS]:
        try:
            fid = uuid.UUID(raw.strip())
        except ValueError:
            raise HTTPException(422, "finding_ids must be comma-separated UUIDs") from None
        try:
            out[str(fid)] = _state(await _saved_finding(db, fid, ctx.id))
        except HTTPException:
            continue
    return out


@router.post("/{finding_id}")
async def accept_file(
    finding_id: uuid.UUID,
    user: User = Depends(current_user),
    ctx: WorkspaceContext = Depends(require_workspace_approver),
    db: AsyncSession = Depends(get_db),
) -> dict:
    _require_cohort(ctx)
    f = await _saved_finding(db, finding_id, ctx.id)
    payload = dict(f.payload or {})
    upload = payload.get("upload")
    if not (isinstance(upload, dict) and upload.get("status") == "uploaded"):
        raise HTTPException(409, "Only a file that was saved to the folder can be used as a source")
    who = user.email or str(user.id)
    at = datetime.now(timezone.utc).isoformat()
    # The version accepted: the hash of the bytes Tret saved. Earlier turns' reads of
    # this file count as evidence only when they read this version
    # (`engine/earlier_evidence.py`); an acceptance with no hash (an older one)
    # backs no earlier read.
    version = upload.get("sha256") or payload.get("content_sha256")
    payload["accepted_as_input"] = {"by": who, "at": at, **({"sha256": version} if version else {})}
    _record(payload, "accept", who, at)
    f.payload = payload  # a new dict, so the JSONB change is detected
    await db.commit()
    return _state(f)


@router.delete("/{finding_id}")
async def unaccept_file(
    finding_id: uuid.UUID,
    user: User = Depends(current_user),
    ctx: WorkspaceContext = Depends(require_workspace_approver),
    db: AsyncSession = Depends(get_db),
) -> dict:
    _require_cohort(ctx)
    f = await _saved_finding(db, finding_id, ctx.id)
    payload = dict(f.payload or {})
    if payload.get("accepted_as_input"):
        payload["accepted_as_input"] = None
        _record(payload, "unaccept", user.email or str(user.id), datetime.now(timezone.utc).isoformat())
    f.payload = payload
    await db.commit()
    return _state(f)
