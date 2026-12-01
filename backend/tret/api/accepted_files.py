"""Accept a file Tret saved as a source (cohort edition).

A file Tret saved to the member's folder (the `connected_write` finding a chat
save or `propose_connected_write` creates) is marked written-by-Tret, so reads
of it never count as evidence for the number check. A member who has checked
such a file can accept it: `payload["accepted_as_input"] = {"by", "at"}` on that
finding, which `engine/tools.py::_written_by_tret` honours in every later
session of the workspace. Un-accepting removes the key.

Workspace-scoped like every finding endpoint: a finding in another workspace is
a 404, never a 403. Any member who can see the finding may accept it.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from tret.api.auth import current_user
from tret.api.workspace import WorkspaceContext, current_workspace, project_in_workspace
from tret.db.engine import get_db
from tret.db.models import Finding, User

router = APIRouter(prefix="/api/accepted-files", tags=["accepted-files"])

MAX_IDS = 200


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
    ctx: WorkspaceContext = Depends(current_workspace),
    db: AsyncSession = Depends(get_db),
) -> dict:
    f = await _saved_finding(db, finding_id, ctx.id)
    payload = dict(f.payload or {})
    upload = payload.get("upload")
    if not (isinstance(upload, dict) and upload.get("status") == "uploaded"):
        raise HTTPException(409, "Only a file that was saved to the folder can be used as a source")
    payload["accepted_as_input"] = {
        "by": user.email or str(user.id),
        "at": datetime.now(timezone.utc).isoformat(),
    }
    f.payload = payload  # a new dict, so the JSONB change is detected
    await db.commit()
    return _state(f)


@router.delete("/{finding_id}")
async def unaccept_file(
    finding_id: uuid.UUID,
    user: User = Depends(current_user),
    ctx: WorkspaceContext = Depends(current_workspace),
    db: AsyncSession = Depends(get_db),
) -> dict:
    f = await _saved_finding(db, finding_id, ctx.id)
    payload = dict(f.payload or {})
    payload.pop("accepted_as_input", None)
    f.payload = payload
    await db.commit()
    return _state(f)
