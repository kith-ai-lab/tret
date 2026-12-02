"""tret — an open-source AI harness platform for non-technical knowledge work."""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI
from starlette.datastructures import MutableHeaders

from tret import __version__
from tret.api import (
    accepted_files as accepted_files_api,
    analytics,
    auth,
    auto_approve as auto_approve_api,
    batch_shares as batch_shares_api,
    batches as batches_api,
    budgets as budgets_api,
    chat,
    chat_files as chat_files_api,
    chat_preview as chat_preview_api,
    connections as connections_api,
    database_connections as database_connections_api,
    disclosure_reports as disclosure_reports_api,
    docs,
    documents,
    edition as edition_api,
    emissions_settings as emissions_settings_api,
    eval_credibility as eval_credibility_api,
    eval_divergence as eval_divergence_api,
    eval_jury as eval_jury_api,
    eval_tournaments as eval_tournaments_api,
    findings,
    footprint as footprint_api,
    guardrails as guardrails_api,
    harnesses,
    lessons as lessons_api,
    pack_builder,
    packs,
    peer_taxonomy as peer_taxonomy_api,
    report_extractions as report_extractions_api,
    routing,
    runs,
    settings as settings_api,
    telemetry as telemetry_api,
    version as version_api,
    workspaces as workspaces_api,
)
from tret.config import enforce_production_safety, get_settings
from tret.db.engine import get_engine, get_session_factory
from tret.db.migrate import ensure_schema
from tret.engine.extensions import get_extension_registry, load_extensions
from tret.evaluation import extract_one
from tret.net import log_egress_at_boot
from tret.providers.catalog import dynamic_refresh_loop, get_catalog
from tret.services import collections as collections_service
from tret.services import lifecycle
from tret.services.telemetry import sender_loop as telemetry_sender_loop
from tret.storage import describe_line, get_store

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("tret")

# ── security response headers ─────────────────────────────────────────────────
# tret sets no CORS middleware and the session cookie is already `SameSite=lax`
# (tret/api/auth.py), which is the actual CSRF defense — these four headers are
# a different concern: clickjacking (X-Frame-Options), MIME-sniffing
# (X-Content-Type-Options), referrer leakage across origins, and a CSP as a
# backstop against script injection reaching anywhere it could act on the
# session. Mirrored verbatim in frontend/nginx.conf for the docker-compose
# deployment path, which serves the same built SPA without ever going through
# this backend.
#
# script-src carries one hash rather than 'unsafe-inline': frontend/index.html
# has exactly one inline script (the dark-mode pre-paint check, so a stored
# preference never flashes light) and nothing else needs inline script.
# 'unsafe-inline' would have covered it too, but would also have covered any
# script an XSS bug ever manages to inject — the one thing this header exists
# to rule out. If that inline script's contents change, recompute the hash
# (`sha256(content)`, base64) and update it here **and** in nginx.conf, or the
# built SPA's dark-mode preload is silently blocked (degraded, not broken: the
# app still renders, just with an occasional light-mode flash before React's
# own theme state takes over).
#
# style-src keeps 'unsafe-inline': React's `style={{...}}` becomes inline
# `style="..."` attributes, which CSP's style-src (not script-src) governs, and
# there is no equivalent hash-per-element scheme worth the churn for those.
# connect-src 'self' covers /api/runs/{id}/events (same-origin SSE). One
# exception to "nothing in the bundle calls a different origin": the Google
# Picker (frontend/src/components/shared/googleDrivePicker.ts) loads
# `https://apis.google.com/js/api.js` (script-src), renders in a
# `https://docs.google.com` iframe (frame-src) and makes XHRs to
# `https://content.googleapis.com` and `https://docs.google.com` (connect-src)
# — those three origins are the minimal widening needed for it, added to
# script-src/frame-src/connect-src only, nothing else loosened.
# frame-src also allows `blob:`: the written-file viewer shows a PDF in an iframe
# from a blob URL it builds itself out of bytes fetched from /api (always typed
# application/pdf). 'self' does not cover blob URLs, so without it the preview is blank.
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "script-src 'self' 'sha256-t9DNwLQDLCEhXVRmNTkJe02dNWmqy1VO8ME4IVgsRDk=' https://apis.google.com; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "font-src 'self' data:; "
    "connect-src 'self' https://content.googleapis.com https://docs.google.com; "
    "frame-src 'self' blob: https://docs.google.com; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)

class _LiveTasks:
    """The union of several task registries, re-read on every iteration, so a
    task added to one of them after the drain started is still waited on."""

    def __init__(self, *registries: set[asyncio.Task]) -> None:
        self._registries = registries

    def __iter__(self):
        return iter([t for registry in self._registries for t in list(registry)])


async def _drain_in_flight_runs(
    db, tasks: set[asyncio.Task], deadline_seconds: float
) -> None:
    """Give whatever runs `tasks` are still executing up to `deadline_seconds`
    to reach their own terminal state before this process exits, polling once
    a second and logging how many are still outstanding.

    Two live deploys each marked a run still genuinely in progress with
    `reconcile.ORPHAN_ERROR` — the run hadn't crashed, it just hadn't finished
    by the moment the old process exited, so the new process's startup sweep
    (`sweep_orphaned_runs`) found its row still `running` and closed it out.
    Waiting here, before *this* process exits, gives an ordinary run the
    chance to reach `completed`/`failed` on its own, so that sweep never even
    sees it next boot. `tasks` is the union of `tret.api.runs`'s, `tret.api.chat`'s
    and `tret.api.findings`'s (approval-time packaging) background-task
    registries in production (each task wraps one run or one packaging job)
    — an injectable set in tests, so a fake engine's tasks can stand in for
    it without booting a real app.

    Only a run still executing once the deadline passes is left non-terminal
    — closed out right here (`sweep_orphaned_runs`, reused unchanged rather
    than duplicated) instead of waiting on a next boot nothing guarantees is
    coming soon. Never cancels an overrunning task: killing it mid-write
    would trade one bad outcome for a worse one, so it is simply left to run
    (and exit with the process) while its row gets marked the same way a
    truly killed process's leftover row always has been.
    """
    from tret.services.reconcile import sweep_orphaned_runs

    deadline = asyncio.get_event_loop().time() + deadline_seconds
    remaining = {t for t in tasks if not t.done()}
    while remaining and asyncio.get_event_loop().time() < deadline:
        log.info(
            "shutdown: draining %d in-flight run(s) (up to %.0fs)...",
            len(remaining),
            deadline_seconds,
        )
        await asyncio.sleep(1)
        remaining = {t for t in tasks if not t.done()}
    if remaining:
        log.warning(
            "shutdown: %d run(s) still in flight after the %.0fs drain window; "
            "marking as orphaned rather than leaving them non-terminal",
            len(remaining),
            deadline_seconds,
        )
    else:
        log.info("shutdown: all in-flight run(s) finished within the drain window")
    await sweep_orphaned_runs(db)


SECURITY_HEADERS: dict[str, str] = {
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
}

def build_security_headers(settings) -> dict[str, str]:
    """The headers `SecurityHeadersMiddleware` adds, for this deployment.

    With no `frame_ancestors` configured this is exactly `SECURITY_HEADERS`
    (the nginx CSP in frontend/nginx.conf is pinned to the same default by
    tests/test_security_headers.py). With some, the app may be embedded by
    those hosts only (e.g. as a Microsoft Teams tab): `X-Frame-Options` has
    no way to name an allowed parent besides the long-obsolete ALLOW-FROM, so
    it is dropped (every browser that matters honours CSP `frame-ancestors`
    over it) and the CSP's `frame-ancestors 'none'` becomes `'self'` plus the
    listed sources, every other directive unchanged. The entries were
    validated by `Settings._parse_frame_ancestors`; a source with no scheme
    gets `https://` so a plain-HTTP parent can never be named by omission.
    """
    ancestors = settings.frame_ancestors or []
    if not ancestors:
        return dict(SECURITY_HEADERS)
    sources = " ".join(a if a.startswith("https://") else f"https://{a}" for a in ancestors)
    csp = CONTENT_SECURITY_POLICY.replace(
        "frame-ancestors 'none'", f"frame-ancestors 'self' {sources}"
    )
    headers = {k: v for k, v in SECURITY_HEADERS.items() if k != "X-Frame-Options"}
    headers["Content-Security-Policy"] = csp
    return headers


# Strict-Transport-Security is the fifth header, but only on a response that
# actually travelled over TLS: a browser ignores HSTS received over plain HTTP
# anyway, and a self-hosted tret on http://localhost or behind a docker-compose
# nginx must never be told to pin a hostname to HTTPS for a year. "Over TLS"
# means the ASGI scheme is https, or the TLS-terminating proxy in front says so
# (Fly sets X-Forwarded-Proto). Deliberately no `preload`, and NOT mirrored in
# frontend/nginx.conf — that path has no TLS of its own to vouch for.
HSTS_HEADER = ("Strict-Transport-Security", "max-age=31536000; includeSubDomains")


def _served_over_tls(scope) -> bool:
    if scope.get("scheme") == "https":
        return True
    for name, value in scope.get("headers", ()):
        if name == b"x-forwarded-proto":
            return value.split(b",", 1)[0].strip().lower() == b"https"
    return False


class SecurityHeadersMiddleware:
    """Adds the headers above to every response that doesn't already set them.

    Pure ASGI rather than `BaseHTTPMiddleware`: the latter buffers a response
    to let middleware read/rewrite it, which does not play well with the
    long-lived SSE stream `GET /api/runs/{id}/events` depends on. This instead
    wraps `send` and only ever touches the single `http.response.start`
    message, so a streaming response's later `http.response.body` messages
    pass through untouched.

    "Doesn't already set them" matters for one route today:
    `api/findings.py`'s deliverable HTML export sets its own much stricter,
    sandboxed CSP (and its own X-Content-Type-Options / Referrer-Policy) for a
    document rendered from model-authored markdown — this middleware must
    never widen that back out.
    """

    def __init__(self, app, headers: dict[str, str] | None = None):
        self.app = app
        self.headers = headers or SECURITY_HEADERS

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        over_tls = _served_over_tls(scope)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in self.headers.items():
                    if name not in headers:
                        headers[name] = value
                if over_tls and HSTS_HEADER[0] not in headers:
                    headers[HSTS_HEADER[0]] = HSTS_HEADER[1]
            await send(message)

        await self.app(scope, receive, send_with_headers)


@asynccontextmanager
async def lifespan(app: FastAPI):
    lifecycle.mark_draining(app, False)  # a fresh process is never draining
    # Collection runs launch targets from background tasks with no request in
    # hand; this is the app whose draining flag stops them (services/collections.py).
    collections_service.bind_app(app)
    from tret.services.analysis import log_lane_status

    await log_lane_status()  # unvetted analysis lane: log which sandbox it got (no-op when off)
    # Enforce the single-instance assumption the run event bus depends on,
    # before anything else touches the database: a deploy handover's brief
    # overlap is retried out (services/instance_lock.py), and only once that
    # is settled does it make sense to ask "what did the prior instance leave
    # behind" below — sweeping orphaned runs while an old machine might still
    # legitimately be finishing them would be exactly backwards.
    from tret.services.instance_lock import acquire_instance_lock

    instance_lock = await acquire_instance_lock()
    # Bring the schema to the Alembic head — including adopting a legacy
    # create_all database created by an older release — then run the idempotent
    # seed. tret/db/migrate.py explains the three states this handles; a
    # database it cannot classify raises SchemaUpgradeError and startup fails
    # here on purpose, rather than crashing later on a missing column.
    await ensure_schema(get_engine())
    from tret.services.bootstrap import bootstrap

    async with get_session_factory()() as db:
        await bootstrap(db)
    # A prior process's runs stuck at queued/running are, on this single-
    # instance deployment, orphaned by definition — nothing else could still
    # be executing them. Swept and their post-run hooks fired here: after
    # extension registration (`load_extensions`, above, in create_app — a
    # hook needs a loaded billing extension to reach), and before the
    # extension startup tasks below, so nothing an extension warms at boot
    # (a credit balance cache, say) is built against runs still wrongly
    # showing as in-flight.
    #
    # Skipped when `instance_lock.state == "lost"`: Postgres,
    # TRET_INSTANCE_LOCK=warn (the default), and another process already held
    # the key when this one's retry budget ran out. `InstanceLock(None, ...)`
    # looks identical for "lost" and "not_applicable" (SQLite, or the check
    # off entirely) if this only inspected `._conn` — that ambiguity is
    # exactly the bug: a machine that lost the race is not "the only instance,
    # nothing else could still be executing these runs", it is a *second*
    # instance next to one that may well still be executing them, and sweeping
    # here would fail every run the live machine has not finished yet and
    # double-meter it when it does.
    from tret.services.reconcile import sweep_orphaned_runs

    boot_swept = False
    if instance_lock.state == "lost":
        log.error(
            "skipping the orphaned-run sweep: this process lost the instance lock "
            "(TRET_INSTANCE_LOCK=warn) — another instance may still be running and "
            "legitimately finishing runs this process would otherwise wrongly fail"
        )
    else:
        async with get_session_factory()() as db:
            await sweep_orphaned_runs(db)
        # Same reasoning for approval-time packaging: a `running` record can only
        # belong to a task the previous process took down with it. Best effort:
        # a sweep that cannot run (schema not yet at head, a test's minimal
        # session) must never keep the app from booting — the stale-takeover
        # path in `package-retry` still covers whatever it would have closed.
        try:
            async with get_session_factory()() as db:
                await findings.sweep_orphaned_packaging(db)
        except Exception:  # noqa: BLE001 — boot must not depend on this sweep
            log.warning("orphaned-packaging sweep skipped", exc_info=True)
        # Collection targets whose run the sweep above just failed, and the
        # collections they belong to (services/collections.py). Same best effort.
        try:
            from tret.services.collections import sweep_orphaned_collections

            async with get_session_factory()() as db:
                await sweep_orphaned_collections(db)
        except Exception:  # noqa: BLE001 — boot must not depend on this sweep
            log.warning("orphaned-collection sweep skipped", exc_info=True)
        boot_swept = True
    # M2: a stored workspace's emissions override document can stop validating
    # without anyone touching it (tret itself tightening a rule, e.g.
    # `PROVIDER_KEY_RE`) — a run against it already fails open, silently, so
    # this is the one place an operator learns about it at all. Read-only,
    # never auto-migrates; logs one WARNING per failing workspace.
    from tret.services.emission_settings import check_workspace_emissions_documents

    async with get_session_factory()() as db:
        await check_workspace_emissions_documents(db)
    # Extension seam: awaited, so an extension whose startup work (warming a
    # cache, checking its own schema) must finish before the app is reachable
    # gets to block boot on it. No-op with no extensions loaded.
    await get_extension_registry().run_startup_tasks()
    # Discover local + dynamic models in the background. Deliberately *not*
    # awaited: a boot must never depend on a reachable Ollama or on
    # openrouter.ai, and a slow or hanging model server must not hold the socket
    # closed. Scheduling it here is what makes a headless run on a fresh process
    # able to route to a local or dynamic model without anyone opening the UI
    # first (the router also calls `warm_once()` as a backstop, for the run that
    # arrives before this task finishes).
    warm_task = asyncio.create_task(get_catalog().warm())
    # After boot the dynamic catalog would otherwise refresh only when someone
    # calls GET /api/models; this keeps it (and the ZDR list) current every TTL.
    catalog_refresh_task = asyncio.create_task(dynamic_refresh_loop(get_catalog()))
    # Opt-in anonymous telemetry (tret/services/telemetry.py) — same shape as
    # warm_task above: created here, cancelled on shutdown below. Off by
    # default; the task itself resolves whether it is actually allowed to
    # send anything on each tick (contract §1) and never raises.
    telemetry_task = asyncio.create_task(telemetry_sender_loop())
    # Before "ready", so anything switched off is visible above the line an
    # operator reads as success. A deployment with egress off looks exactly like
    # a deployment with a bad API key; this is the difference.
    log_egress_at_boot(logger=log)
    # Where document bytes live (docs/storage.md). Resolved here so a misconfigured
    # s3 backend (no bucket) stops the boot instead of failing the first upload.
    log.info("%s", describe_line(get_store(get_settings())))
    # Batches that were running pick up where they left off. Last, after the
    # extension startup tasks, and only on a process that held the instance lock
    # for the sweeps: a second machine never launches rows the first is running.
    # Background tasks, never awaited; failing here must not break startup.
    if boot_swept:
        # A tournament left running by the old process is paused, never resumed on its own:
        # continuing it spends money, so it takes an explicit resume.
        try:
            from tret.evaluation.tournament import recover_running

            if await recover_running():
                log.warning("evaluation tournaments left running were paused (restart); resume them on purpose")
        except Exception:  # noqa: BLE001
            log.warning("tournament recovery skipped", exc_info=True)
        try:
            from tret.evaluation.credibility import recover_running as recover_credibility

            if await recover_credibility():
                log.warning("credibility passes left running were paused (restart); resume them on purpose")
        except Exception:  # noqa: BLE001
            log.warning("credibility recovery skipped", exc_info=True)
        try:
            await collections_service.launch_auto_resumed()
        except Exception:  # noqa: BLE001
            log.warning("batch auto-resume skipped", exc_info=True)
    from tret.api.teams_auth import teams_chat_enabled

    if teams_chat_enabled(get_settings()):
        from tret.teams import chat as teams_chat_startup

        removed = await asyncio.to_thread(teams_chat_startup.cleanup_stale_temp_files)
        if removed:
            log.info("removed %d stale Teams file temp file(s)", removed)
    log.info("tret is ready")
    try:
        yield
    finally:
        # First thing: refuse new runs and chat turns for the rest of this
        # process's life (tret/services/lifecycle.py) — anything accepted
        # now would only be marked process_restart by the sweep below.
        lifecycle.mark_draining(app)
        # Shutdown: stop waiting on a network call nobody needs the answer to.
        warm_task.cancel()
        with suppress(asyncio.CancelledError):
            await warm_task
        catalog_refresh_task.cancel()
        with suppress(asyncio.CancelledError):
            await catalog_refresh_task
        telemetry_task.cancel()
        with suppress(asyncio.CancelledError):
            await telemetry_task
        # Drain whatever runs are still executing before this process exits
        # — see _drain_in_flight_runs's docstring for the deploy bug this
        # closes. Skipped under the same "lost" condition the startup sweep
        # above skips under: a process that lost the instance lock is not
        # the single instance actually executing these runs, so marking
        # anything non-terminal here would be exactly as wrong as it would
        # be at startup.
        if instance_lock.state == "lost":
            log.error(
                "skipping the shutdown drain: this process lost the instance lock "
                "(TRET_INSTANCE_LOCK=warn) — another instance may still be running "
                "and legitimately finishing runs this process must not touch"
            )
        else:
            async with get_session_factory()() as db:
                # All three registries: Workbench runs live in `runs`, chat turns
                # in `chat` — a drain that watched only one would sweep the
                # other's live run as an orphan while it was still executing —
                # and approval-time packaging in `findings`. A packaging task
                # still unfinished at the deadline leaves its `running` record
                # for the stale-takeover retry; the sweep touches runs only.
                # A live view, not a snapshot: a collection target finishing
                # mid-drain spawns its follow-up task into its registry, and the
                # drain must wait for that one too (no new target launches while
                # draining — `collections._launch` checks the flag).
                # Single-report extractions (client drafts) first: give them the drain window, then
                # cancel what is left so each run ends `cancelled` / "interrupted by shutdown" (a
                # caller can retry) rather than as an orphan the sweep below marks `failed`.
                if not await extract_one.drain_extractions(get_settings().shutdown_drain_seconds):
                    await extract_one.cancel_extractions(5.0)
                await _drain_in_flight_runs(
                    db,
                    _LiveTasks(
                        runs._background_tasks,
                        chat._background_tasks,
                        findings._packaging_tasks,
                        collections_service._collection_tasks,
                    ),
                    get_settings().shutdown_drain_seconds,
                )
        # Cards for events the drain above just produced (a run settling).
        from tret.services import notifications

        await notifications.drain(5.0)
        from tret.teams import chat as teams_chat

        await teams_chat.drain_bridges(2.0)
        # Release last: a process that never actually held the lock (SQLite,
        # TRET_INSTANCE_LOCK=off, or a `warn` that lost the race) closes
        # nothing here — see InstanceLock.release.
        await instance_lock.release()


def _safe_static_file(root: Path, request_path: str) -> Path | None:
    """The file `request_path` names inside `root`, or None if it escapes.

    `root` must already be resolved. Returns None for anything that is not a
    regular file contained in `root` — traversal (encoded or not), absolute
    paths, symlinks pointing outside, and NUL bytes all land here.
    """
    if not request_path:
        return None
    try:
        candidate = (root / request_path).resolve()
        if not candidate.is_relative_to(root):
            return None
        if not candidate.is_file():
            return None
    except (OSError, ValueError):
        # ValueError: embedded NUL. OSError: symlink loops, name too long, etc.
        return None
    return candidate


def create_app() -> FastAPI:
    # Fail fast, before the socket is bound: TRET_ENVIRONMENT=production must
    # not run on the shipped development secrets. See docs/hardening.md.
    enforce_production_safety(log=log)

    app = FastAPI(title="tret", version=__version__, lifespan=lifespan)
    app.add_middleware(SecurityHeadersMiddleware, headers=build_security_headers(get_settings()))
    app.include_router(auth.router)
    # Teams, members and invites (api/workspaces.py) — always mounted, like
    # api/workspace.py's context resolution: tenancy primitives are core, not
    # gated behind multi_tenant/auth_mode.
    app.include_router(workspaces_api.router)
    app.include_router(workspaces_api.invite_accept_router)
    # Generic OIDC login (tret/api/oidc.py) — mounted only when an issuer is
    # configured, so every self-hosted deployment (the default) never even
    # imports this module. See config.py::oidc_issuer.
    if get_settings().oidc_issuer:
        from tret.api import oidc as oidc_api

        app.include_router(oidc_api.router)
    # Microsoft Teams tab sign-in (tret/api/teams_auth.py) — mounted only when
    # a Teams app registration is configured, same precedent as OIDC above.
    from tret.api.teams_auth import teams_enabled

    if teams_enabled(get_settings()):
        from tret.api import teams_auth as teams_auth_api

        app.include_router(teams_auth_api.router)
    # Teams bot (notifications and approval cards): its endpoint and its
    # notification sink exist only when the bot secret, client id and app URL are set.
    from tret.api.teams_auth import teams_bot_enabled

    if teams_bot_enabled(get_settings()):
        from tret.api import teams_bot as teams_bot_api
        from tret.teams import notify as teams_notify

        app.include_router(teams_bot_api.router)
        teams_notify.register()
    app.include_router(analytics.router)
    app.include_router(chat.router)
    app.include_router(chat_files_api.router)
    app.include_router(accepted_files_api.router)
    app.include_router(chat_preview_api.router)
    app.include_router(runs.router)
    app.include_router(footprint_api.router)
    # Dry-run routing preview (tret/api/routing.py) — reads the same router as
    # a real run but persists nothing; mounted alongside runs.router since it
    # answers the same question a run's own `routing` event does, just before
    # a run exists.
    app.include_router(routing.router)
    app.include_router(harnesses.router)
    app.include_router(documents.router)
    app.include_router(disclosure_reports_api.router)
    app.include_router(peer_taxonomy_api.router)
    app.include_router(report_extractions_api.router)
    app.include_router(eval_jury_api.router)
    app.include_router(eval_tournaments_api.router)
    app.include_router(eval_tournaments_api.anchors_router)
    app.include_router(eval_credibility_api.router)
    app.include_router(eval_divergence_api.router)
    # Reference documentation, read straight out of `docs/` so the methodology the
    # product displays is the methodology in the repository (tret/api/docs.py).
    app.include_router(docs.router)
    app.include_router(findings.router)
    # Batches (tret/api/batches.py): one engine run per target, tracked through
    # the approvals and packaging above. The one router serves /api/batches and
    # the deprecated /api/collections alias.
    app.include_router(batches_api.router)
    # Sharing a batch read-only with another workspace (tret/api/batch_shares.py).
    app.include_router(batch_shares_api.router)
    # Pack lessons (tret/api/lessons.py): list/review/retire, the same
    # blessing-gate shape as findings above, applied to a pack's own
    # per-workspace memory instead of a run's output.
    app.include_router(lessons_api.router)
    # In-app pack builder (Plan Phase D): draft CRUD + validate/test-install/
    # export. Additive to the path-install and archive-install surfaces below,
    # never a replacement for either. Mounted *before* `packs.router`: FastAPI
    # matches routes in registration order, and packs.router's own
    # `GET|DELETE /api/packs/{pack_id}` would otherwise swallow
    # `GET|POST /api/packs/drafts` first, failing pack_id's UUID conversion
    # with a 422 rather than ever reaching this router's list/create routes.
    app.include_router(pack_builder.router)
    app.include_router(packs.router)
    app.include_router(settings_api.router)
    app.include_router(emissions_settings_api.router)
    app.include_router(edition_api.router)
    app.include_router(auto_approve_api.router)
    app.include_router(guardrails_api.router)
    # Per-workspace period spend budget settings (tret/api/budgets.py) — same
    # "/api/workspace/settings/..." convention as emissions settings above.
    app.include_router(budgets_api.router)
    # Workspace connections (Google Drive / Microsoft 365 OAuth) — always
    # mounted, like workspaces_api above: every provider simply reports
    # `configured: false` (GET /api/connections/providers) until an operator
    # sets its client id/secret or an extension supplies one.
    app.include_router(connections_api.router)
    # Read-only Postgres/Supabase connections (404 unless TRET_DB_CONNECTIONS).
    app.include_router(database_connections_api.router)
    # Opt-in anonymous telemetry admin card (tret/api/telemetry.py) — always
    # mounted, like settings_api above: it reports the effective state
    # honestly (locked off by default) rather than the route disappearing.
    app.include_router(telemetry_api.router)
    # After every core router: an extension's own router (if it adds one) is
    # additive to the open-source API surface, never a replacement for it.
    # No-op with TRET_EXTENSIONS unset — load_extensions still runs, and sets
    # the singleton get_extension_registry() returns to a default that allows
    # everything and mounts nothing.
    load_extensions(app, get_settings().extensions)

    @app.get("/api/healthz")
    async def healthz():
        return {"ok": True}

    # Release number + git sha, unauthenticated like healthz (tret/api/version.py).
    app.include_router(version_api.router)

    # Single-app deployments (Fly, etc.): serve the built SPA from the backend.
    frontend_dir = get_settings().serve_frontend_dir
    if frontend_dir:
        from fastapi.responses import FileResponse
        from fastapi.staticfiles import StaticFiles

        # Resolved once, at startup: every request is checked for containment
        # against this real path, so no request can escape the served directory.
        dist = Path(frontend_dir).resolve()
        index = dist / "index.html"
        if index.is_file():
            app.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")

            @app.get("/{full_path:path}", include_in_schema=False)
            async def spa(full_path: str):
                # This route is unauthenticated and `full_path` is fully client
                # controlled. ASGI servers percent-decode the request path but do
                # NOT normalize it, so "%2e%2e%2f" arrives as a real ".." segment
                # and Path.__truediv__ happily absorbs both that and an absolute
                # path. Containment is therefore checked on the *resolved* path
                # (which also collapses symlinks) rather than by string matching.
                served = _safe_static_file(dist, full_path)
                if served is not None:
                    return FileResponse(served)
                # Unknown paths are SPA deep links: hand back the app shell.
                # `no-cache` (revalidate, not "never store"): the shell is the
                # only unhashed file, and served without a header a browser
                # heuristically kept it for days — after a deploy, users ran
                # the old bundle until they hard-reloaded, because the stale
                # shell still named the old hashed asset. The assets under
                # /assets carry a content hash in their name and stay
                # cacheable as before.
                return FileResponse(index, headers={"Cache-Control": "no-cache"})

    return app


app = create_app()
