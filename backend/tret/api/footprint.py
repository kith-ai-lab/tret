"""Footprint page data: one read-only, workspace-scoped bundle.

The cohort "Footprint" page replaces Runs, Analytics and Emissions with one
view of credits, energy, carbon and water by session, run and model, plus what
Tret checked on its replies. The existing run list does not carry the as-recorded
energy split, the baseline dollars or the per-reply checks, and the checks live
inside each conversation's message JSON, so fetching them from the browser would
mean opening every session one by one. This endpoint reads them in two bounded
queries instead.

Everything is read as recorded (never recomputed at today's factors) and a
missing figure is `None`, never 0. Row counts are capped; `truncated` says so.
Any authenticated workspace member may read it, like `GET /api/runs`.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tret.api.auth import current_user
from tret.api.workspace import WorkspaceContext, current_project, current_workspace
from tret.db.engine import get_db
from tret.db.models import AnalysisRun, Conversation, Run, User
from tret.services.emissions import emission_summary_fields, energy_wh_field

router = APIRouter(prefix="/api/footprint", tags=["footprint"])

MAX_RUNS = 5000
MAX_CONVERSATIONS = 500
MAX_CHECKS = 5000


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return _aware(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except ValueError:
        return None


def _num(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _run_row(run: Run) -> dict:
    accounting = run.energy_accounting if isinstance(run.energy_accounting, dict) else {}
    fields = emission_summary_fields(accounting)
    cost = accounting.get("cost") if isinstance(accounting.get("cost"), dict) else {}
    baseline = accounting.get("baseline") if isinstance(accounting.get("baseline"), dict) else {}
    baseline_usd = cost.get("baseline_usd")
    if baseline_usd is None:
        baseline_usd = baseline.get("cost_usd")
    avoided_usd = fields.get("avoided_usd")
    if avoided_usd is None:
        avoided_usd = cost.get("avoided_usd")
    return {
        "id": str(run.id),
        "conversation_id": str(run.conversation_id) if run.conversation_id else None,
        "parent_run_id": str(run.parent_run_id) if run.parent_run_id else None,
        "task_type": run.task_type,
        "status": run.status,
        "model_used": run.model_used,
        "input_tokens": run.input_tokens or 0,
        "output_tokens": run.output_tokens or 0,
        "cache_read_tokens": run.cache_read_tokens or 0,
        "cache_write_tokens": run.cache_write_tokens or 0,
        "cost_usd": float(run.cost_usd or 0),
        # Energy with the data-centre overhead (the run column) and the IT load
        # alone (the accounting block's own figure). Both null when no estimate.
        "energy_wh": energy_wh_field(run.energy_wh),
        "energy_wh_compute": _num(accounting.get("energy_wh")),
        "co2e_g": fields.get("co2e_g"),
        "co2e_g_low": fields.get("co2e_g_low"),
        "co2e_g_high": fields.get("co2e_g_high"),
        "water_ml": fields.get("water_ml"),
        "grid_co2e_basis": accounting.get("grid_co2e_basis"),
        "avoided_usd": _num(avoided_usd),
        "baseline_usd": _num(baseline_usd),
        "created_at": run.created_at.isoformat() if run.created_at else None,
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
    }


def _check_row(
    message: dict, conversation_id: str, run: Run | None, analysis_count: int
) -> dict:
    grounding = message.get("grounding") if isinstance(message.get("grounding"), dict) else None
    guardrails = (run.guardrails if run is not None else None) or message.get("guardrails")
    html = guardrails.get("html_check") if isinstance(guardrails, dict) else None
    html_problem = (
        isinstance(html, dict) and html.get("status") == "issues" and not html.get("repaired")
    )
    stop_reason = (run.stop_reason if run is not None else None) or message.get("stop_reason")
    status = grounding.get("status") if grounding else None
    if grounding and grounding.get("checked") is False and status not in ("off", "skipped"):
        status = "skipped"
    unsupported = grounding.get("unsupported") if grounding else None
    return {
        "conversation_id": conversation_id,
        "run_id": message.get("run_id"),
        "ts": message.get("ts"),
        "model_used": message.get("model_used"),
        # clean | repaired | unresolved | off | skipped | null (no record).
        "number_check": status,
        "unsupported_count": len(unsupported) if isinstance(unsupported, list) else 0,
        "own_method_runs": analysis_count,
        "html_problem": bool(html_problem),
        "cut_off": stop_reason == "max_tokens" or bool(message.get("truncated")),
    }


@router.get("")
async def footprint(
    days: int | None = Query(default=None, ge=1, le=3650),
    user: User = Depends(current_user),
    ctx: WorkspaceContext = Depends(current_workspace),
    db: AsyncSession = Depends(get_db),
):
    """Runs (top-level and helper runs) and per-reply checks for this workspace,
    newest first. `days` limits both to that many days back; omit for all time."""
    empty = {"runs": [], "checks": [], "runs_truncated": False, "checks_truncated": False}
    project = await current_project(db, ctx.id)
    if project is None:
        return empty
    cutoff = datetime.now(timezone.utc) - timedelta(days=days) if days else None

    run_query = select(Run).where(Run.project_id == project.id)
    if cutoff is not None:
        run_query = run_query.where(Run.created_at >= cutoff.replace(tzinfo=None))
    run_query = run_query.order_by(Run.created_at.desc(), Run.id.desc()).limit(MAX_RUNS + 1)
    runs = list((await db.execute(run_query)).scalars())
    runs_truncated = len(runs) > MAX_RUNS
    runs = runs[:MAX_RUNS]

    conv_query = select(Conversation).where(Conversation.project_id == project.id)
    if cutoff is not None:
        conv_query = conv_query.where(Conversation.updated_at >= cutoff.replace(tzinfo=None))
    conv_query = conv_query.order_by(Conversation.updated_at.desc()).limit(MAX_CONVERSATIONS + 1)
    conversations = list((await db.execute(conv_query)).scalars())
    conversations_truncated = len(conversations) > MAX_CONVERSATIONS
    conversations = conversations[:MAX_CONVERSATIONS]

    conv_ids = [c.id for c in conversations]
    run_by_id: dict[str, Run] = {}
    top_of: dict[str, str] = {}
    analysis_by_top: dict[str, int] = {}
    if conv_ids:
        for r in (
            await db.execute(select(Run).where(Run.conversation_id.in_(conv_ids)))
        ).scalars():
            run_by_id[str(r.id)] = r
            top_of[str(r.id)] = str(r.root_run_id or r.id)
        counts = (
            await db.execute(
                select(AnalysisRun.run_id, func.count())
                .where(AnalysisRun.run_id.in_([r.id for r in run_by_id.values()]))
                .group_by(AnalysisRun.run_id)
            )
        ).all()
        for rid, n in counts:
            top = top_of.get(str(rid), str(rid))
            analysis_by_top[top] = analysis_by_top.get(top, 0) + n

    checks: list[dict] = []
    for conv in conversations:
        for m in conv.messages or []:
            if not isinstance(m, dict) or m.get("role") != "assistant" or not m.get("run_id"):
                continue
            ts = _parse_ts(m.get("ts"))
            if cutoff is not None and (ts is None or ts < cutoff):
                continue
            rid = str(m["run_id"])
            checks.append(
                _check_row(m, str(conv.id), run_by_id.get(rid), analysis_by_top.get(rid, 0))
            )
    checks.sort(key=lambda c: c.get("ts") or "", reverse=True)
    checks_truncated = conversations_truncated or len(checks) > MAX_CHECKS
    return {
        "runs": [_run_row(r) for r in runs],
        "checks": checks[:MAX_CHECKS],
        "runs_truncated": runs_truncated,
        "checks_truncated": checks_truncated,
    }
