"""A small, generic emitter for things people may want to hear about, so core
code never imports a delivery channel.

Core announces an event (`emit("finding.waiting", workspace_id=..., finding_id=...)`)
and whoever registered a sink decides what to do with it. Today the only sink is
the Microsoft Teams notifier (`tret/teams/notify.py`); an extension can add its
own with `ExtensionAPI.add_notification_sink`.

Events and payloads:

    finding.waiting   {finding_id}     a draft finding is waiting for a human
    finding.decided   {finding_id}     a finding was approved or rejected
    run.settled       {run_id}         a run reached a terminal status
    batch.settled     {collection_id, status}   a batch left `running`

Contract:

* `emit` is called from async code but is a plain function: it never blocks,
  never raises, and returns at once. With no sink registered it does nothing at
  all (no task, no session), so a deployment that uses none is unaffected.
* Otherwise it schedules ONE background task, tracked in `_tasks` (drained at
  shutdown by `drain`, like the other background-task sets in main.py), that
  calls each sink in turn with its OWN fresh database session. A sink that
  raises is logged and the next one still runs; its session is never shared
  with the caller, so a failed statement cannot poison the caller's transaction.
* Sinks that touch the database wrap that work in `slot()` (at most four at a
  time), and never while waiting on a lock of their own.
* An event describes a fact that is ALREADY committed. Emit after the commit:
  the sink reads the rows through a different session.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
import weakref
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession

from tret.db.engine import get_session_factory

log = logging.getLogger("tret.notifications")

EVENTS = ("finding.waiting", "finding.decided", "run.settled", "batch.settled")

# (db, event, workspace_id, payload) -> None
NotificationSink = Callable[[AsyncSession, str, "uuid.UUID | None", dict], Awaitable[None]]

_sinks: list[NotificationSink] = []
# Strong references, so a scheduled dispatch is not garbage-collected mid-flight.
_tasks: set[asyncio.Task] = set()
# `slot()` bounds how many sink bodies touch the database at once, so a burst of
# events cannot hold the whole connection pool. It is NOT taken by `_dispatch`: a
# sink takes it only around its actual database and network work, never while it
# waits on a lock of its own, so one busy run cannot starve other workspaces.
MAX_CONCURRENT_DISPATCH = 4
_semaphores: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = (
    weakref.WeakKeyDictionary()
)


@asynccontextmanager
async def slot():
    loop = asyncio.get_running_loop()
    sem = _semaphores.get(loop)
    if sem is None:
        sem = _semaphores[loop] = asyncio.Semaphore(MAX_CONCURRENT_DISPATCH)
    async with sem:
        yield


def register_sink(fn: NotificationSink) -> None:
    if fn not in _sinks:
        _sinks.append(fn)


def clear_sinks() -> None:
    """Tests only: forget every registered sink."""
    _sinks.clear()


def has_sinks() -> bool:
    return bool(_sinks)


def emit(event: str, *, workspace_id: uuid.UUID | None, **payload) -> None:
    """Announce `event`. Never raises, returns immediately, does nothing when no
    sink is registered."""
    if not _sinks:
        return
    try:
        task = asyncio.get_running_loop().create_task(_dispatch(event, workspace_id, payload))
    except Exception:  # noqa: BLE001 - no running loop (sync caller): drop it, never fail the caller
        log.debug("notification %s dropped: no running event loop", event)
        return
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def _dispatch(event: str, workspace_id: uuid.UUID | None, payload: dict) -> None:
    for sink in list(_sinks):
        try:
            async with get_session_factory()() as db:
                await sink(db, event, workspace_id, payload)
        except Exception:  # noqa: BLE001 - one broken sink must not stop the next
            log.exception("notification sink %r failed on %s", sink, event)


async def drain(timeout: float) -> None:
    """Wait up to `timeout` seconds for scheduled dispatches (shutdown). Never
    cancels one: a half-sent card is worse than a late one."""
    pending = {t for t in _tasks if not t.done()}
    if not pending:
        return
    await asyncio.wait(pending, timeout=timeout)


async def run_settled_post_run_hook(db, run, workspace_id) -> None:
    """Core's own post-run hook (registered in `engine/extensions.py::
    load_extensions`, so the boot and shutdown orphan sweeps reach it too):
    announce `run.settled`. Fired for every run kind; a sink filters."""
    emit("run.settled", workspace_id=workspace_id, run_id=run.id)
