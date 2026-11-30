"""Stage 2 extraction of ONE normalised report, outside any batch (disclosure evaluation engine, PR 10).

`extract_report` is what a client draft needs: the same extractor the `disclosure_extract` batch
profile runs (`batches/profiles/disclosure_extract.extract_report_in_run`), but for a single report
with no batch and no batch target. It files a real `Run` (task_type `structured_call`, the
`_structured_call` marker, the workspace's system extractor harness) and hands it to
`engine/direct.execute_direct`, so the cost cap, the pre-run billing gate, the post-run hooks,
energy accounting and the runs UI apply exactly as for batch extraction.

The result is stored with `batch_target_id=None`. The peer pools only read extractions that
belong to a batch target (`pools._candidates`), so such a report can never become a pool member:
a client's private draft is never anyone's peer. The model is always the router's pick under an
`auto` policy; a pin is refused.

`extract_report` returns as soon as the run row exists and the run is started in the background;
poll `extraction_status(db, report_id, run_id=...)`, or pass `wait=True` to return when it is done.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select

from tret.batches.profiles.disclosure_extract import OFF_MESSAGE, extract_enabled, extract_report_in_run
from tret.batches.rubrics import STRUCTURED_CALL_KEY
from tret.config import get_settings
from tret.db.models import DisclosureReport, PeerPoolMember, Project, ReportExtraction, ReportModule, Run
from tret.engine import direct
from tret.engine.extensions import get_extension_registry
from tret.engine.routed_call import RoutedCallError, check_policy
from tret.evaluation import extract as ex
from tret.evaluation.modules import ModuleSet, ModuleSetError, load_module_set
from tret.services.workspace import ensure_extractor_harness

log = logging.getLogger("tret.extract_one")

DRAFT_KEY = "_extract_single"
INTERRUPTED_ERROR = "interrupted by shutdown"
RUNNING = ("queued", "running")

_tasks: set[asyncio.Task] = set()


class ExtractOneError(Exception):
    """The report cannot be extracted (off, not found, not normalised, a pinned policy, ...)."""

    def __init__(self, message: str, status: int = 409, code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        # machine-readable reason: off, not_found, not_normalised, batch_report, pool_member,
        # bad_module_set, bad_policy, already_extracting
        self.code = code


def _now() -> datetime:
    return datetime.now(timezone.utc)


class _SingleExtract:
    """The `profile` `execute_direct` runs for one report with no batch."""

    direct = True

    def __init__(self, *, report_id: uuid.UUID, module_set: ModuleSet, window_tokens: int, services: Any = None) -> None:
        self.report_id, self.module_set, self.window_tokens, self.services = report_id, module_set, window_tokens, services

    async def run_direct(self, ctx):
        if self.services is not None:
            ctx.services = self.services
        return await extract_report_in_run(
            ctx, report_id=self.report_id, module_set=self.module_set, window_tokens=self.window_tokens,
            batch_target_id=None, source_target_id=None,
        )


async def extract_report(
    db,
    *,
    workspace_id: uuid.UUID,
    report_id: uuid.UUID,
    model_policy: dict | None = None,
    created_by: uuid.UUID | None = None,
    services: Any = None,
    module_set_path: str | None = None,
    session_factory: Any = None,
    wait: bool = False,
) -> uuid.UUID:
    """Extract the modules of one normalised report as a real `Run` and return the run's id.

    Commits the run row on `db`, then starts `execute_direct` in the background (or awaits it with
    `wait=True`). Raises `ExtractOneError` while extraction is off, for a report that is not in
    `workspace_id`, one that is not `normalised`, a bad module set, or a policy that pins a model."""
    from tret.db.engine import get_session_factory

    if not extract_enabled():
        raise ExtractOneError(OFF_MESSAGE, code="off")
    report = await db.get(DisclosureReport, report_id)
    project = await db.get(Project, report.project_id) if report is not None else None
    if report is None or project is None or project.workspace_id != workspace_id:
        raise ExtractOneError("Report not found", 404, code="not_found")
    if report.status != "normalised" or not report.markdown_key:
        raise ExtractOneError(f"the report is {report.status}, not normalised", code="not_normalised")
    # a standalone draft only: a batch's report (or one a peer pool read) is never re-extracted here,
    # because this path stores `batch_target_id=None` and would overwrite the batch's extraction
    in_batch = report.batch_target_id is not None or (
        await db.execute(
            select(ReportExtraction.id).where(
                ReportExtraction.disclosure_report_id == report.id, ReportExtraction.batch_target_id.is_not(None)
            ).limit(1)
        )
    ).first() is not None
    if in_batch:
        raise ExtractOneError(
            "the report belongs to a batch: extract_report is for standalone drafts only", code="batch_report"
        )
    if (
        await db.execute(select(PeerPoolMember.id).where(PeerPoolMember.disclosure_report_id == report.id).limit(1))
    ).first() is not None:
        raise ExtractOneError(
            "the report belongs to a peer pool: extract_report is for standalone drafts only", code="pool_member"
        )
    try:
        module_set = load_module_set(module_set_path)
        policy = check_policy(model_policy)
    except ModuleSetError as e:
        raise ExtractOneError(str(e), 422, code="bad_module_set") from e
    except RoutedCallError as e:
        raise ExtractOneError(str(e), 422, code="bad_policy") from e
    # one extraction per draft at a time: a second call while one is queued or running would bill twice
    # and race on the stored result
    live = (
        await db.execute(
            select(Run.id, Run.task_input).where(Run.project_id == report.project_id, Run.status.in_(RUNNING))
        )
    ).all()
    for live_id, ti in live:
        if (ti or {}).get(DRAFT_KEY) and (ti or {}).get("report_id") == str(report.id):
            raise ExtractOneError(f"an extraction of this report is already queued or running (run {live_id})", code="already_extracting")
    harness = await ensure_extractor_harness(db, workspace_id)
    run = Run(
        id=uuid.uuid4(), project_id=report.project_id, harness_id=harness.id, task_type=direct.TASK_TYPE,
        task_input={
            "message": f"Extract the disclosure modules of report {report.id}",
            "_label": f"extract:{report.id}",
            "report_id": str(report.id),
            STRUCTURED_CALL_KEY: True,
            DRAFT_KEY: True,
        },
        document_ids=[], created_by=created_by,
    )
    db.add(run)
    await db.commit()
    run_id = run.id
    factory = session_factory or get_session_factory()
    profile = _SingleExtract(
        report_id=report.id, module_set=module_set, services=services,
        window_tokens=max(8000, int(get_settings().extract_window_tokens)),
    )

    async def go() -> None:
        try:
            await direct.execute_direct(run_id, profile, factory, model_policy=policy)
        except asyncio.CancelledError:
            await asyncio.shield(_close_interrupted(factory, run_id, workspace_id))
            raise

    if wait:
        await go()
    else:
        task = asyncio.create_task(go())
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
    return run_id


async def _close_interrupted(factory: Any, run_id: uuid.UUID, workspace_id: uuid.UUID) -> None:
    """Every run this module's task is cancelled on ends `cancelled` with `INTERRUPTED_ERROR`, so a caller
    can tell a shutdown from a real failure and retry. A run cut off before `execute_direct` started it
    is closed here with its post-run hooks; a run it started closed itself out as `cancelled` (with the
    time-limit wording), and only its error is rewritten."""
    try:
        async with factory() as db:
            run = await db.get(Run, run_id, populate_existing=True)
            if run is None:
                return
            if run.status == "cancelled":
                run.error = INTERRUPTED_ERROR
                await db.commit()
                return
            if run.status not in RUNNING:
                return
            run.status, run.error, run.finished_at = "cancelled", INTERRUPTED_ERROR, _now()
            await db.commit()
            await get_extension_registry().run_post_run_hooks(db, run, workspace_id)
    except Exception:  # noqa: BLE001
        log.warning("extraction run %s could not be closed out after its interruption", run_id, exc_info=True)


async def drain_extractions(deadline_seconds: float) -> bool:
    """Wait up to `deadline_seconds` for the background extractions of this process. True when none are left."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + deadline_seconds
    while True:
        pending = {t for t in _tasks if not t.done()}
        if not pending:
            return True
        remaining = deadline - loop.time()
        if remaining <= 0:
            return False
        await asyncio.wait(pending, timeout=remaining)


async def cancel_extractions(timeout_seconds: float = 10.0) -> int:
    """Shutdown: cancel the extractions this process still has in flight and wait (up to
    `timeout_seconds`) for each to close its run out as `cancelled` / `INTERRUPTED_ERROR`.
    Returns how many were cancelled."""
    pending = {t for t in _tasks if not t.done()}
    for t in pending:
        t.cancel()
    if pending:
        await asyncio.wait(pending, timeout=timeout_seconds)
    return len(pending)


async def extraction_status(
    db, report_id: uuid.UUID, *, run_id: uuid.UUID | None = None, module_set_path: str | None = None
) -> dict[str, Any]:
    """Where the extraction of `report_id` stands, for polling.

    `state`: `running` (the run named by `run_id` is queued or running), `extracted` or `partial`
    (a result is stored for this extractor version and module set), `interrupted` (the run was cancelled by a
    shutdown: nothing usable stored, retry), `failed` (the run failed with no usable result stored, or
    only a failed result is stored) or `none` (nothing was started).
    Also `run_id`, `run_status`, `error`, `extraction_id` and `modules` (the names of the modules
    found, stored with their text)."""
    out: dict[str, Any] = {
        "state": "none", "run_id": str(run_id) if run_id else None, "run_status": None, "error": None,
        "extraction_id": None, "modules": [],
    }
    run = await db.get(Run, run_id, populate_existing=True) if run_id else None
    if run is not None:
        out["run_status"], out["error"] = run.status, run.error
        if run.status in RUNNING:
            out["state"] = "running"
            return out
    module_set = load_module_set(module_set_path)
    row = (
        await db.execute(
            select(ReportExtraction).where(
                ReportExtraction.disclosure_report_id == report_id,
                ReportExtraction.extractor_version == ex.EXTRACTOR_VERSION,
                ReportExtraction.module_set == module_set.ident,
            )
        )
    ).scalar_one_or_none()
    if row is not None:
        out["extraction_id"] = str(row.id)
        out["state"] = row.status
        if row.status == ex.STATUS_FAILED and not out["error"]:
            out["error"] = "no window could be extracted"
        out["modules"] = list(
            (
                await db.execute(
                    select(ReportModule.module).where(ReportModule.extraction_id == row.id, ReportModule.present.is_(True))
                    .order_by(ReportModule.module)
                )
            ).scalars()
        )
    if run is not None and run.status in ("failed", "cancelled") and out["state"] not in (ex.STATUS_EXTRACTED, ex.STATUS_PARTIAL):
        out["state"] = "interrupted" if run.status == "cancelled" and run.error == INTERRUPTED_ERROR else "failed"
    return out


__all__ = ["ExtractOneError", "cancel_extractions", "drain_extractions", "extract_report", "extraction_status"]
