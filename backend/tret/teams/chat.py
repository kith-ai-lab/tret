"""The conversational Teams bot: a message in a one-to-one chat becomes a turn in
an ordinary tret chat session, and the agent's reply is streamed back.

Two halves:

* `handle_message` / `handle_card_action` (called from `api/teams_bot.py`): who
  is this, which workspace and session, commands, attached files, then the same
  `start_chat_turn` the web app's send route uses, so no pre-run check can be
  skipped. It answers Teams at once; the run continues in the background.
* `relay_run`: a tracked background task that subscribes to the run's events on
  the in-process bus and relays them to the chat: informative and streaming
  updates (Bot Connector REST, at most one request a second, strictly in
  sequence), then a final message. Tool names, arguments and results never leave
  tret; the reply text is the product and is sent as is.

The bridge uses the in-process event bus, so it only works on a single process.
If a restart interrupts a run, the `run.settled` sink (`notify.py`) delivers the
stored reply or an apology (see `interrupted_run`).
"""
from __future__ import annotations

import asyncio
import logging
import mimetypes
import re
import time
import uuid
from collections import OrderedDict
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import HTTPException
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from tret.api.auth import credential_version
from tret.api.teams_auth import _find_identity
from tret.api.workspace import WorkspaceContext, user_memberships
from tret.config import Settings, get_settings
from tret.db.engine import get_session_factory
from tret.db.models import (
    Conversation,
    Finding,
    Project,
    Run,
    TeamsConversation,
    User,
    Workspace,
    WorkspaceMember,
)
from tret.engine.events import get_event_bus
from tret.net import build_client
from tret.net.policy import MODE_OFF, MODE_ON, VERIFY_PUBLIC, ClassPolicy
from tret.services.documents import MAX_DOCUMENT_BYTES
from tret.services.identity import live_workspaces
from tret.teams import cards, connector

log = logging.getLogger("tret.teams")

MAX_TEXT_CHARS = 32_000
MAX_FILES = 5
FILE_CONTENT_TYPE = "application/vnd.microsoft.teams.file.download.info"
FILE_TIMEOUT_SECONDS = 30.0
TEXT_CAP = 20_000  # the most text one Teams message carries here
CAP_NOTE = "\n\n… Open tret for the full answer."
MIN_STREAM_INTERVAL = 1.0
STREAM_CUTOVER_SECONDS = 8 * 60  # Teams closes a stream 10 minutes after its first request
CUTOVER_NOTE = "\n\nStill working. The full answer will follow in a new message."
FILES_ONLY_TEXT = "See the attached files."
COMMANDS = {
    "help": "show this list",
    "new": "start a new session",
    "workspace": "choose the workspace",
    "stop": "stop the reply that is being written",
}

# Injectable for tests.
_clock = time.monotonic

_live: set[str] = set()  # run ids with a bridge task in this process
_bridge_tasks: set[asyncio.Task] = set()
_work_tasks: set[asyncio.Task] = set()
_notice_tasks: set[asyncio.Future] = set()  # the shielded "restarted" attempts
_from_teams: "OrderedDict[str, None]" = OrderedDict()  # run ids started from Teams (bounded)
_FROM_TEAMS_MAX = 1000
PERIODIC_SECONDS = 30.0
TERMINAL_STATUSES = ("completed", "completed_without_output", "failed", "cancelled")


def live_bridges() -> set[str]:
    return set(_live)


def was_started_from_teams(run_id) -> bool:
    return str(run_id) in _from_teams


def _remember(run_id: str) -> None:
    _from_teams[run_id] = None
    while len(_from_teams) > _FROM_TEAMS_MAX:
        _from_teams.popitem(last=False)


async def drain_bridges(timeout: float) -> None:
    """Shutdown: give live bridges `timeout` seconds to finish, then cancel the
    rest. Every bridge clears its row's `active_run_id` on the way out."""
    # Worst case here: 1 s (messages) + `timeout` + RESTART_NOTICE_SECONDS + 1 s.
    cancelled = [t for t in _work_tasks if not t.done()]
    for task in cancelled:
        task.cancel()  # a message still downloading or starting: nothing was promised yet
    if cancelled:
        await asyncio.wait(cancelled, timeout=1.0)
    pending = {t for t in _bridge_tasks if not t.done()}
    if not pending:
        return
    _, still = await asyncio.wait(pending, timeout=timeout)
    for task in still:
        task.cancel()
    # A cancelled bridge makes one bounded, shielded attempt to tell the person;
    # wait for the bridges and for those attempts, together.
    waiting = {*still, *(t for t in _notice_tasks if not t.done())}
    if waiting:
        await asyncio.wait(waiting, timeout=RESTART_NOTICE_SECONDS + 1.0)


# ── helpers ──────────────────────────────────────────────────────────────────
def _capped(text: str) -> str:
    return text if len(text) <= TEXT_CAP else text[:TEXT_CAP] + CAP_NOTE


async def _say(db: AsyncSession, conv: TeamsConversation, card: dict) -> None:
    """Send a card into the chat. No transaction is open during the send; callers
    reload anything they need afterwards."""
    service_url, conversation_id = conv.service_url, conv.conversation_id
    await db.rollback()
    try:
        await connector.send_activity(service_url, conversation_id, cards.message_activity(card))
    except Exception:  # noqa: BLE001 - a reply that cannot be sent must not fail the webhook
        log.warning("teams: reply not sent", exc_info=True)


async def _notice(db: AsyncSession, conv: TeamsConversation, text: str) -> None:
    await _say(db, conv, cards.notice_card(text))


async def resolve_user(db: AsyncSession, who: tuple[str, str]) -> User | None:
    """The linked, active user whose link is still current, or None."""
    ident = await _find_identity(db, *who)
    user = await db.get(User, ident.user_id) if ident is not None else None
    if user is None or user.disabled or ident.linked_cv != credential_version(user):
        return None
    return user


async def _workspaces(db: AsyncSession, user_id: uuid.UUID) -> dict[uuid.UUID, tuple[Workspace, str]]:
    """The user's current, live workspaces with Teams chat not switched off:
    id -> (workspace, role)."""
    memberships = await user_memberships(db, user_id)
    live = await live_workspaces(db, memberships)
    out = {}
    for m in memberships:
        ws = live.get(m.workspace_id)
        if ws is not None and (ws.settings or {}).get("teams_notifications") is not False:
            out[ws.id] = (ws, m.role)
    return out


def strip_mention(text: str) -> str:
    return re.sub(r"^\s*<at>.*?</at>", "", text or "", count=1, flags=re.S).strip()


# ── files in ─────────────────────────────────────────────────────────────────
def file_url_allowed(url: object, settings: Settings) -> bool:
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
        host, port = (parts.hostname or "").lower(), parts.port
    except ValueError:
        return False
    if parts.scheme != "https" or parts.username or parts.password or port not in (None, 443) or not host:
        return False
    return any(host == h or host.endswith("." + h) for h in settings.teams_file_hosts or [])


def _file_policy(url: str) -> ClassPolicy:
    host = (urlsplit(url).hostname or "").lower()
    return ClassPolicy(
        name="teams-files",
        mode=MODE_OFF if get_settings().egress.strip().lower() == "off" else MODE_ON,
        allow_hosts=frozenset({host}),
        allow_http=False,
        standard_ports_only=True,
        # The allowlist of suffixes is operator-widenable, so it is not the only
        # guard: every address the host resolves to must be public.
        verify_addresses=VERIFY_PUBLIC,
        max_bytes=0,
        timeout_seconds=FILE_TIMEOUT_SECONDS,
    )


class FileProblem(Exception):
    pass


async def _download(url: str, dest: Path) -> None:
    """Stream `url` to `dest`: https, one host, redirects off, NO credentials of
    any kind, 30 s overall, aborted and deleted past the document size cap. The
    URL carries a temporary credential, so it is never logged."""
    try:
        async with asyncio.timeout(FILE_TIMEOUT_SECONDS):
            async with build_client("teams-files", policy=_file_policy(url), timeout=FILE_TIMEOUT_SECONDS) as client:
                async with client.stream("GET", url) as response:
                    if response.status_code != 200:
                        raise FileProblem("download refused")
                    total = 0
                    with dest.open("wb") as sink:
                        async for chunk in response.aiter_bytes(64 * 1024):
                            total += len(chunk)
                            if total > MAX_DOCUMENT_BYTES:
                                raise FileProblem("too large")
                            sink.write(chunk)
    except FileProblem:
        dest.unlink(missing_ok=True)
        raise
    except Exception as exc:  # noqa: BLE001 - EgressDenied, timeouts, transport errors
        dest.unlink(missing_ok=True)
        raise FileProblem(type(exc).__name__) from None
    except BaseException:  # cancellation: leave no partial file behind
        dest.unlink(missing_ok=True)
        raise


def _file_attachments(activity: dict) -> tuple[list[dict], bool]:
    """(Teams file attachments, whether any other attachment was ignored)."""
    files, ignored = [], False
    for att in activity.get("attachments") or []:
        if isinstance(att, dict) and att.get("contentType") == FILE_CONTENT_TYPE:
            files.append(att)
        else:
            ignored = True
    return files, ignored


def _validate_files(files: list[dict]) -> str | None:
    """Every attachment's address, checked before anything is downloaded."""
    settings = get_settings()
    for att in files:
        name = att.get("name") if isinstance(att.get("name"), str) else "file"
        content = att.get("content") if isinstance(att.get("content"), dict) else {}
        if not file_url_allowed(content.get("downloadUrl"), settings):
            return f"I could not read {cards.clean(name, 100) or 'file'}: that download address is not allowed."
    return None


async def _download_all(files: list[dict], temps: list[Path]) -> str | None:
    """Download every file to a temp path (appended to `temps` as they are made,
    so the caller can always clean up). A problem notice, or None."""
    storage_dir = Path(get_settings().storage_dir).resolve()
    storage_dir.mkdir(parents=True, exist_ok=True)
    for att in files:
        name = att.get("name") if isinstance(att.get("name"), str) else "file"
        shown = cards.clean(name, 100) or "file"
        temp = storage_dir / f".incoming-teams-{uuid.uuid4().hex}.part"
        temps.append(temp)
        try:
            await _download(att["content"]["downloadUrl"], temp)
        except FileProblem as exc:
            why = "it is over the size limit" if str(exc) == "too large" else "the download failed"
            return f"I could not read {shown}: {why}."
    return None


async def _store_all(
    db: AsyncSession, files: list[dict], temps: list[Path], user_id: uuid.UUID, workspace_id: uuid.UUID
) -> tuple[list[uuid.UUID], str | None]:
    """Store the downloaded files. If any fails, the ones already stored are
    deleted again: all or nothing."""
    from tret.api.documents import delete_stored_documents, store_document_file

    ids: list[uuid.UUID] = []
    for att, temp in zip(files, temps, strict=True):
        name = att.get("name") if isinstance(att.get("name"), str) else "file"
        shown = cards.clean(name, 100) or "file"
        try:
            doc = await store_document_file(
                db, path=temp, filename=name, content_type=mimetypes.guess_type(name)[0],
                user_id=user_id, workspace_id=workspace_id,
            )
        except HTTPException:
            await db.rollback()
            problem = f"I could not read {shown}: that file type or size is not accepted."
        except Exception:  # noqa: BLE001
            await db.rollback()
            log.warning("teams: a file could not be stored", exc_info=True)
            problem = f"I could not read {shown}."
        else:
            ids.append(doc.id)
            continue
        await delete_stored_documents(db, ids)
        return [], problem
    return ids, None


# ── de-duplication of redelivered activities ─────────────────────────────────
_SEEN_MAX = 2000
_SEEN_TTL = 600.0
_seen: "OrderedDict[str, float]" = OrderedDict()


def accept_activity(activity_id: object) -> bool:
    """True the first time an activity id is seen (within ten minutes), False for a
    redelivery. Bounded in size and age."""
    if not isinstance(activity_id, str) or not activity_id:
        return True
    now = time.monotonic()
    while _seen and (len(_seen) > _SEEN_MAX or now - next(iter(_seen.values())) > _SEEN_TTL):
        _seen.popitem(last=False)
    if activity_id in _seen:
        return False
    _seen[activity_id] = now
    return True


_starting: set[uuid.UUID] = set()  # conversation rows with a message being started


def unmark(run_id: uuid.UUID) -> None:
    _live.discard(str(run_id))


def run_is_live(row: TeamsConversation) -> bool:
    return bool(row.active_run_id and row.active_run_id in _live)


# ── messages in ──────────────────────────────────────────────────────────────
async def _pick_workspace(
    db: AsyncSession, row: TeamsConversation, options: dict
) -> uuid.UUID | None:
    if row.workspace_id in options:
        return row.workspace_id
    if len(options) == 1:
        return next(iter(options))
    return None


def _picker(options: dict) -> dict:
    return cards.workspace_picker_card([(str(wid), ws.name) for wid, (ws, _r) in options.items()])


async def handle_message(
    db: AsyncSession, activity: dict, who: tuple[str, str], row: TeamsConversation, *, is_draining
) -> None:
    """The cheap, inline part of a message: identity, size, commands, the address of
    every attachment, the workspace. Anything slow (downloads, the session, the run)
    happens in a tracked background task, so Teams gets its 200 at once."""
    row_id = row.id
    user = await resolve_user(db, who)
    if user is None:
        # Nothing else: no session, no echo of what they wrote.
        await _say(db, row, cards.welcome_card(False, None, cards.open_link(get_settings(), "/")))
        return
    options = await _workspaces(db, user.id)
    if not options:
        await _notice(db, row, "Chat is not available for your workspaces.")
        return

    text = strip_mention(activity.get("text") or "")
    files, ignored = _file_attachments(activity)
    if len(text) > MAX_TEXT_CHARS:
        await _notice(db, row, "That message is too long.")
        return

    command = text.lower()
    if command in COMMANDS and not files:
        await _command(db, command, row, user, options)
        return

    if len(files) > MAX_FILES:
        await _notice(db, row, f"I can read at most {MAX_FILES} files in one message.")
        return
    if not text and not files:
        if ignored:
            await _notice(db, row, "I can read files you attach, but not pasted images yet.")
        return
    if not text:
        text = FILES_ONLY_TEXT
    problem = _validate_files(files)
    if problem is not None:
        await _notice(db, row, problem)
        return

    workspace_id = await _pick_workspace(db, row, options)
    if workspace_id is None:
        await _say(db, row, _picker(options))
        return
    if row.workspace_id != workspace_id:
        row.workspace_id, row.chat_conversation_id = workspace_id, None
        await db.commit()
    row = await db.get(TeamsConversation, row_id)
    activity_id = activity.get("id") if isinstance(activity.get("id"), str) else None
    conversation_id = (activity.get("conversation") or {}).get("id")
    # A redelivery first, so it never gets a spurious "busy" reply.
    if activity_id and not accept_activity(f"{conversation_id}|{activity_id}"):
        return
    # One start at a time per person. Test and add with no await between them.
    if row_id in _starting or run_is_live(row):
        busy_run = row.active_run_id if run_is_live(row) else None
        if busy_run:
            await _say(db, row, cards.busy_card(busy_run))
        else:
            await _notice(db, row, "Still working on the last message.")
        return
    _starting.add(row_id)
    user_id = user.id
    await db.rollback()
    try:
        spawn_work(
            _process_message(row_id, user_id, workspace_id, text, files, activity_id, is_draining)
        )
    except BaseException:
        _starting.discard(row_id)
        raise


def spawn_work(coro) -> asyncio.Task:
    task = asyncio.get_running_loop().create_task(coro)
    _work_tasks.add(task)
    task.add_done_callback(_work_tasks.discard)
    return task


async def _post_to_row(row_id: uuid.UUID, card: dict) -> None:
    target = await _target(row_id)
    if target is None:
        return
    try:
        await connector.send_activity(
            target["service_url"], target["conversation_id"], cards.message_activity(card)
        )
    except Exception:  # noqa: BLE001
        log.warning("teams: reply not sent", exc_info=True)


async def _process_message(
    row_id: uuid.UUID,
    user_id: uuid.UUID,
    workspace_id: uuid.UUID,
    text: str,
    files: list[dict],
    reply_to: str | None,
    is_draining,
) -> None:
    """Attachments, session, run and bridge, with sessions of its own: no
    transaction is ever held across a download or a send. `is_draining` is asked
    at the moment the run would start, not when the message arrived."""
    from tret.api import chat as chat_api
    from tret.api.documents import delete_stored_documents

    temps: list[Path] = []
    document_ids: list[uuid.UUID] = []
    started = False
    marked: list[uuid.UUID] = []
    try:
        if files:
            problem = await _download_all(files, temps)
            if problem is not None:
                await _post_to_row(row_id, cards.notice_card(problem))
                return
        async with get_session_factory()() as db:
            user = await db.get(User, user_id)
            options = await _workspaces(db, user_id) if user is not None else {}
            if user is None or user.disabled or workspace_id not in options:
                await db.rollback()
                await _post_to_row(row_id, cards.notice_card("Chat is not available for your workspaces."))
                return
            ws, role = options[workspace_id]
            ctx = WorkspaceContext(ws, role)
            if files:
                document_ids, problem = await _store_all(db, files, temps, user_id, workspace_id)
                if problem is not None:
                    await db.rollback()
                    await _post_to_row(row_id, cards.notice_card(problem))
                    return
            row = await db.get(TeamsConversation, row_id)
            chat_id = row.chat_conversation_id
            session = await db.get(Conversation, chat_id) if chat_id else None
            if session is None or session.created_by != user_id or (
                await db.get(Project, session.project_id)
            ).workspace_id != workspace_id:
                session = await chat_api.create_chat_session(db, user=user, workspace=ctx)
                row.chat_conversation_id = session.id
                await db.commit()
            session_id = session.id

            async def mark_started(new_run_id: uuid.UUID) -> None:
                # Durable BEFORE the run can settle: the settle sink and a restart both
                # rely on `active_run_id` and the in-memory marks to know this run is ours.
                current = await db.get(TeamsConversation, row_id)
                current.active_run_id, current.reply_to_id = str(new_run_id), reply_to
                await db.commit()
                mark_live(new_run_id)
                marked.append(new_run_id)

            try:
                run_id = await chat_api.start_chat_turn(
                    db, user=user, workspace=ctx, conversation_id=session_id, text=text,
                    document_ids=document_ids, draining=bool(is_draining()), on_created=mark_started,
                )
                # Immediately: a run is never marked live without a bridge for it.
                start_bridge(run_id, row_id)
                started = True
            except chat_api.ChatBusyError as busy:
                await db.rollback()
                await delete_stored_documents(db, document_ids)
                await _post_to_row(row_id, cards.busy_card(busy.active_run_id))
                return
            except HTTPException as exc:
                await db.rollback()
                await delete_stored_documents(db, document_ids)
                await _post_to_row(row_id, cards.notice_card(
                    "tret is restarting. Try again in a minute." if exc.status_code == 503
                    else "Something went wrong. Try again, or open tret."
                ))
                return
            except Exception:  # noqa: BLE001 - never include exception text
                await db.rollback()
                log.warning("teams: chat turn failed to start", exc_info=True)
                await delete_stored_documents(db, document_ids)
                await _post_to_row(row_id, cards.notice_card("Something went wrong. Try again, or open tret."))
                return
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        log.warning("teams: handling a message failed", exc_info=True)
        if not started:
            await _post_to_row(row_id, cards.notice_card("Something went wrong. Try again, or open tret."))
    finally:
        if not started:
            for run in marked:
                unmark(run)  # marked live but no bridge: undo
        _starting.discard(row_id)
        for temp in temps:
            temp.unlink(missing_ok=True)


async def _command(db, command: str, row, user, options) -> None:
    row_id = row.id
    if command == "help":
        lines = "\n".join(f"{name}: {what}" for name, what in COMMANDS.items())
        await _notice(db, row, "Send a message to talk to your agent. Commands (send the word alone):\n" + lines)
    elif command == "new":
        row.chat_conversation_id = None
        await db.commit()
        await _notice(db, await db.get(TeamsConversation, row_id), "Started a new session.")
    elif command == "workspace":
        await _say(db, row, _picker(options))
    elif command == "stop":
        ws_id = row.workspace_id if row.workspace_id in options else None
        done = await _stop(db, row, ws_id)
        await _notice(db, await db.get(TeamsConversation, row_id), "Stopped." if done else "Nothing is running.")


async def _stop(
    db: AsyncSession, row: TeamsConversation, workspace_id: uuid.UUID | None, run_id: str | None = None
) -> bool:
    from tret.api.runs import cancel_run_for

    target = run_id or row.active_run_id
    if not target or workspace_id is None:
        return False
    try:
        result = await cancel_run_for(db, uuid.UUID(target), workspace_id)
    except (HTTPException, ValueError):
        await db.rollback()
        return False
    return bool(result.get("live") or result.get("marked"))


async def _stoppable_workspace(
    db: AsyncSession, user_id: uuid.UUID, row: TeamsConversation, options: dict, run_id: str
) -> uuid.UUID | None:
    """The workspace the clicker may stop `run_id` in, or None. Allowed: this chat's
    active run, or a run of this chat's session started by the same person in the
    chat's workspace (even from the web app). Always inside a CURRENT membership."""
    ws_id = row.workspace_id
    if ws_id not in options:
        return None
    if run_id == row.active_run_id:
        return ws_id
    try:
        run = await db.get(Run, uuid.UUID(run_id))
    except ValueError:
        return None
    if run is None or row.chat_conversation_id is None or run.conversation_id != row.chat_conversation_id:
        return None
    project = await db.get(Project, run.project_id)
    if run.created_by != user_id or project is None or project.workspace_id != ws_id:
        return None
    return ws_id


# ── card clicks ──────────────────────────────────────────────────────────────
def _message(text: str) -> dict:
    return {"statusCode": 200, "type": "application/vnd.microsoft.activity.message", "value": text}


def _card_reply(card: dict) -> dict:
    return {"statusCode": 200, "type": cards.CARD_CONTENT_TYPE, "value": card}


async def handle_card_action(
    db: AsyncSession, verb: str, data: dict, who: tuple[str, str], row: TeamsConversation | None
) -> dict:
    user = await resolve_user(db, who)
    if user is None or row is None:
        return _message("Connect your tret account in the tret tab first.")
    options = await _workspaces(db, user.id)
    row_id = row.id
    if verb == "chat.workspace":
        try:
            chosen = uuid.UUID(str(data.get("workspace_id")))
        except ValueError:
            return _message("Pick a workspace from the list.")
        if chosen not in options:  # only a CURRENT membership of the clicker
            return _message("You don't have access to that workspace.")
        row.workspace_id, row.chat_conversation_id = chosen, None
        await db.commit()
        return _card_reply(cards.notice_card(f"Workspace set to {options[chosen][0].name}."))
    if verb == "chat.stop":
        row = await db.get(TeamsConversation, row_id, populate_existing=True)
        run_id = str(data.get("run_id") or "")
        ws_id = await _stoppable_workspace(db, user.id, row, options, run_id)
        if ws_id is None:
            return _message("That reply is not running any more.")
        stopped = await _stop(db, row, ws_id, run_id)
        return _card_reply(cards.notice_card("Stopped." if stopped else "Nothing is running."))
    return {}


# ── the bridge ───────────────────────────────────────────────────────────────
def mark_live(run_id: uuid.UUID) -> None:
    """Record that this run is being relayed by this process and was started from Teams."""
    _live.add(str(run_id))
    _remember(str(run_id))


def start_bridge(run_id: uuid.UUID, row_id: uuid.UUID, notice: str | None = None) -> asyncio.Task:
    """Start the reply bridge task. `notice`: relay without streaming (a proactive
    message cannot stream): post this text first, then the answer as a plain message."""
    mark_live(run_id)
    task = asyncio.get_running_loop().create_task(relay_run(run_id, row_id, notice))
    _bridge_tasks.add(task)
    task.add_done_callback(_bridge_tasks.discard)
    return task


async def _target(row_id: uuid.UUID) -> dict | None:
    async with get_session_factory()() as db:
        row = await db.get(TeamsConversation, row_id)
        if row is None:
            return None
        return {
            "service_url": row.service_url,
            "conversation_id": row.conversation_id,
            "reply_to_id": row.reply_to_id,
            "session_id": row.chat_conversation_id,
        }


async def _clear_active(row_id: uuid.UUID, run_id: uuid.UUID) -> None:
    try:
        async with get_session_factory()() as db:
            row = await db.get(TeamsConversation, row_id)
            if row is not None and row.active_run_id == str(run_id):
                row.active_run_id = None
                await db.commit()
    except Exception:  # noqa: BLE001
        log.warning("teams: could not clear the active run", exc_info=True)


async def run_reply_text(run_id: uuid.UUID) -> str:
    """The run's stored assistant reply ('' when there is none)."""
    from tret.api.chat import _assistant_message

    async with get_session_factory()() as db:
        run = await db.get(Run, run_id)
        if run is None or run.status not in ("completed", "completed_without_output"):
            return ""  # an unfinished run has no reply yet (its "content" is a placeholder)
        return _assistant_message(run).get("content") or ""


async def _waiting_findings(run_id: uuid.UUID) -> int:
    async with get_session_factory()() as db:
        tree = select(Run.id).where(or_(Run.id == run_id, Run.root_run_id == run_id, Run.parent_run_id == run_id))
        return int(
            (
                await db.execute(
                    select(func.count()).select_from(Finding).where(Finding.run_id.in_(tree), Finding.status == "draft")
                )
            ).scalar_one()
        )


class _EarlySubscription:
    """The event bus's `subscribe` registers its queue only when first iterated.
    This steps it once right away (and lets it run) so the registration is done
    before any network call, then yields the first event and the rest."""

    def __init__(self, source) -> None:
        self._it = source.__aiter__()
        self._first: asyncio.Future | None = None

    async def start(self) -> None:
        self._first = asyncio.ensure_future(self._it.__anext__())
        await asyncio.sleep(0)  # the generator runs up to its first wait: queue registered

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._first is not None:
            first, self._first = self._first, None
            return await first
        return await self._it.__anext__()

    async def close(self) -> None:
        first, self._first = self._first, None
        if first is not None and not first.done():
            first.cancel()
            try:
                await first
            except BaseException:  # noqa: BLE001 - cancelled or already ended
                pass
        try:
            await self._it.aclose()
        except Exception:  # noqa: BLE001
            pass


def cleanup_stale_temp_files(max_age_seconds: float = 3600.0) -> int:
    """At start-up: remove file-intake temp files a crash left behind (older than
    an hour). Returns how many were removed."""
    removed = 0
    directory = Path(get_settings().storage_dir)
    try:
        candidates = list(directory.glob(".incoming-teams-*.part"))
    except OSError:
        return 0
    cutoff = time.time() - max_age_seconds
    for path in candidates:
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)
                removed += 1
        except OSError:
            continue
    return removed


async def relay_run(run_id: uuid.UUID, row_id: uuid.UUID, notice: str | None = None) -> None:
    key = str(run_id)
    state: dict = {"final": False, "stream": None, "target": None}
    try:
        await _relay(run_id, row_id, notice, state)
    except asyncio.CancelledError:
        # Shutdown (or an explicit cancel) while the run is not answered: tell the
        # person, shielded and bounded, so the thread is not left hanging.
        if not state["final"] and state["target"] is not None:
            notice = asyncio.ensure_future(_say_restarted(state))
            _notice_tasks.add(notice)
            notice.add_done_callback(_notice_tasks.discard)
            try:
                await asyncio.wait_for(asyncio.shield(notice), RESTART_NOTICE_SECONDS)
            except BaseException:  # noqa: BLE001 - best effort, incl. a second cancel
                pass
        raise
    except Exception:  # noqa: BLE001
        log.warning("teams: the reply bridge failed", exc_info=True)
        # Still tell the person (fixed text), and close a stream that was left open.
        if not state["final"] and state["target"] is not None:
            try:
                await asyncio.wait_for(_say_failed(state), RESTART_NOTICE_SECONDS)
            except BaseException:  # noqa: BLE001
                pass
    finally:
        # First clear the marker, THEN stop calling the run live: the settle sink
        # must never see a run with neither.
        await _clear_active(row_id, run_id)
        _live.discard(key)


RESTART_NOTICE_SECONDS = 2.0
FAILED_TEXT = "The run failed. Open tret for details."
RESTART_TEXT = "tret restarted while working on this. Send your message again."
ENTITLEMENT_TEXT = "Open tret to see this answer."
INTERRUPTED_TEXT = "The run was interrupted. Send your message again."


async def _say_restarted(state: dict) -> None:
    stream: _Stream | None = state["stream"]
    target = state["target"]
    if stream is not None and stream.id and not stream.closed:
        if await stream.close(RESTART_TEXT):
            return
    await _plain(target, RESTART_TEXT, state.get("open_url") or "/")


async def _say_failed(state: dict) -> None:
    stream: _Stream | None = state["stream"]
    if stream is not None and stream.id and not stream.closed:
        if await stream.close(FAILED_TEXT):
            return
    await _plain(state["target"], FAILED_TEXT, state.get("open_url") or "/")


async def _periodic(run_id: uuid.UUID, row_id: uuid.UUID) -> tuple[bool, str | None]:
    """The check made on every ping and at least every 30 s: (still entitled, the
    run's status when it is terminal, else None)."""
    entitled = await still_entitled(run_id, row_id)
    status = None
    try:
        async with get_session_factory()() as db:
            run = await db.get(Run, run_id)
            if run is not None and run.status in TERMINAL_STATUSES:
                status = run.status
    except Exception:  # noqa: BLE001
        log.warning("teams: could not read the run's status", exc_info=True)
    return entitled, status


async def still_entitled(run_id: uuid.UUID, row_id: uuid.UUID) -> bool:
    """Whether the person may still be sent reply CONTENT: linked (current link),
    active, in an allowed tenant, a current member of the run's workspace, which
    is not archived and has Teams not switched off. Checked before content goes out."""
    try:
        async with get_session_factory()() as db:
            row = await db.get(TeamsConversation, row_id)
            if row is None or not row.installed:
                return False
            allowed = get_settings().teams_allowed_tenants
            if allowed and row.tenant_id.lower() not in allowed:
                return False
            user = await resolve_user(db, (row.tenant_id, row.user_object_id))
            run = await db.get(Run, run_id)
            project = await db.get(Project, run.project_id) if run is not None else None
            if user is None or project is None:
                return False
            member = await db.get(WorkspaceMember, (user.id, project.workspace_id))
            ws = await db.get(Workspace, project.workspace_id)
            return (
                member is not None and ws is not None and ws.archived_at is None
                and (ws.settings or {}).get("teams_notifications") is not False
            )
    except Exception:  # noqa: BLE001 - when in doubt, send no content
        log.warning("teams: entitlement check failed", exc_info=True)
        return False


class _Stream:
    """The state of one run's outbound stream."""

    def __init__(self, target: dict):
        self.t = target
        self.id: str | None = None
        self.seq = 0
        self.ok = True  # still sending updates
        self.closed = False
        self.opened_at: float | None = None
        self.last_at = float("-inf")
        self.content_sent = False

    def due(self) -> bool:
        return _clock() - self.last_at >= MIN_STREAM_INTERVAL

    async def _send(self, activity: dict, *, stream: bool = True) -> str | None:
        try:
            kwargs = {"max_attempts": connector.STREAM_MAX_ATTEMPTS} if stream else {}
            return await connector.send_activity(self.t["service_url"], self.t["conversation_id"], activity, **kwargs)
        except Exception as exc:  # noqa: BLE001
            code = getattr(exc, "code", type(exc).__name__)
            log.warning("teams: a stream request failed (%s); falling back to a plain message", code)
            return None

    async def start(self) -> None:
        entity = {"type": "streaminfo", "streamType": "informative", "streamSequence": 1}
        activity = {"type": "typing", "text": "Working…", "entities": [entity]}
        if self.t.get("reply_to_id"):
            activity["replyToId"] = self.t["reply_to_id"]
        self.seq = 1
        self.opened_at = _clock()
        self.last_at = self.opened_at
        sent = await self._send(activity)
        if sent:
            self.id = sent
        else:
            self.ok = False

    async def update(self, text: str | None) -> None:
        """An informative update (`text` None) or the full text so far."""
        self.seq += 1
        self.last_at = _clock()
        if text is None:
            entity = {"type": "streaminfo", "streamId": self.id, "streamType": "informative",
                      "streamSequence": self.seq}
            activity = {"type": "typing", "text": "Working: using a tool…", "entities": [entity]}
        else:
            entity = {"type": "streaminfo", "streamId": self.id, "streamType": "streaming",
                      "streamSequence": self.seq}
            activity = {"type": "typing", "text": _capped(text), "entities": [entity]}
            self.content_sent = True
        if await self._send(activity) is None:
            self.ok = False

    async def close(self, text: str, card: dict | None = None) -> bool:
        """Close the open stream with a final message (and the answer card)."""
        entity = {"type": "streaminfo", "streamId": self.id, "streamType": "final"}
        activity = {"type": "message", "text": text, "entities": [entity]}
        if card is not None:
            activity["attachments"] = [cards.as_attachment(card)]
        self.closed = True
        self.ok = False
        return await self._send(activity) is not None


async def _plain(target: dict, text: str, open_url: str, waiting: int = 0) -> None:
    activity = {"type": "message", "text": text, "attachments": [cards.as_attachment(cards.answer_card(open_url, waiting))]}
    try:
        await connector.send_activity(target["service_url"], target["conversation_id"], activity)
    except Exception:  # noqa: BLE001
        log.warning("teams: the answer could not be delivered", exc_info=True)


async def _relay(
    run_id: uuid.UUID, row_id: uuid.UUID, notice: str | None, state: dict
) -> None:
    target = await _target(row_id)
    if target is None:
        return
    settings = get_settings()
    open_url = cards.open_link(settings, cards.session_path(target["session_id"]) if target["session_id"] else "/")
    state.update(target=target, open_url=open_url)
    if not await still_entitled(run_id, row_id):
        state["final"] = True  # nothing is sent: no content for someone who lost access
        return
    # Subscribe BEFORE the first network call: nothing the run says is missed while
    # the opening request is in flight.
    events = _EarlySubscription(get_event_bus().subscribe(run_id))
    await events.start()
    try:
        stream = _Stream(target)
        state["stream"] = stream
        if notice is None:
            await stream.start()
        else:
            stream.ok = False  # non-streaming mode: a plain notice now, a plain answer later
            try:
                await connector.send_activity(
                    target["service_url"], target["conversation_id"], {"type": "message", "text": notice}
                )
            except Exception:  # noqa: BLE001
                log.warning("teams: the working notice was not sent", exc_info=True)
        text = ""
        cut_over = False
        last_check = _clock()
        outcome: tuple[str, str | None] | None = None  # ("done"|"error", "cancelled"|"failed")
        async for event in events:
            now = _clock()
            if event.type == "ping" or now - last_check >= PERIODIC_SECONDS:
                last_check = now
                entitled, status = await _periodic(run_id, row_id)
                if not entitled:
                    # Stop relaying content: close the stream with a pointer, or say so.
                    state["final"] = True
                    if stream.id and not stream.closed:
                        await stream.close(ENTITLEMENT_TEXT)
                    else:
                        await _plain(target, ENTITLEMENT_TEXT, open_url)
                    return
                if status is not None:  # finished, and no terminal event reached us
                    outcome = (
                        ("error", "cancelled") if status == "cancelled"
                        else ("error", "failed") if status == "failed" else ("done", None)
                    )
                    break
            if (
                stream.ok and stream.id and not cut_over
                and _clock() - (stream.opened_at or 0) >= STREAM_CUTOVER_SECONDS
            ):
                cut_over = True
                if await still_entitled(run_id, row_id):
                    await stream.close(_capped(text) + CUTOVER_NOTE)
                else:
                    await stream.close(ENTITLEMENT_TEXT)
                    state["final"] = True
                    return
            if event.type == "text_delta":
                text += str((event.data or {}).get("text") or "")
                if stream.ok and stream.id and stream.due():
                    await stream.update(text)
            elif event.type == "tool_call":
                # Never the tool's name, arguments or results.
                if stream.ok and stream.id and not stream.content_sent and stream.due():
                    await stream.update(None)
            elif event.type == "done":
                outcome = ("done", None)
                break
            elif event.type == "error":
                # Never the error's own text: it can name internals. Fixed strings only.
                data = event.data or {}
                outcome = ("error", "cancelled" if data.get("status") == "cancelled" else "failed")
                break
    finally:
        await events.close()
    waiting = 0
    if outcome is None:
        # The bus ended without a terminal event: fall back to what is stored.
        final = await run_reply_text(run_id)
        final = _capped(final) if final else INTERRUPTED_TEXT
    elif outcome[0] == "done":
        waiting = await _waiting_findings(run_id)
        final = await run_reply_text(run_id) or text or "(The run finished without a reply.)"
        final = _capped(final)
    elif outcome[1] == "cancelled":
        final = "Stopped."
    else:
        final = FAILED_TEXT
    state["final"] = True  # from here on the answer is being delivered
    if not await still_entitled(run_id, row_id):
        if stream.id and not stream.closed:
            await stream.close(ENTITLEMENT_TEXT)
        else:
            await _plain(target, ENTITLEMENT_TEXT, open_url)
        return
    # A stream that was opened is closed if possible, even after updates failed.
    if stream.id and not stream.closed and await stream.close(final, cards.answer_card(open_url, waiting)):
        return
    await _plain(target, final, open_url, waiting)


async def interrupted_run(db: AsyncSession, row: TeamsConversation, run_id: uuid.UUID) -> None:
    """A run whose bridge is gone (the process restarted): deliver the stored
    reply if there is one, otherwise ask the person to send the message again.
    Nothing is sent to someone who is no longer entitled to the content."""
    row_id = row.id
    target = {
        "service_url": row.service_url,
        "conversation_id": row.conversation_id,
        "session_id": row.chat_conversation_id,
    }
    run = await db.get(Run, run_id)
    completed = run is not None and run.status in ("completed", "completed_without_output")
    await db.rollback()
    if await still_entitled(run_id, row_id):
        reply = await run_reply_text(run_id) if completed else ""
        text = _capped(reply) if reply else INTERRUPTED_TEXT
        url = cards.open_link(
            get_settings(), cards.session_path(target["session_id"]) if target["session_id"] else "/"
        )
        await _plain(target, text, url)
    await _clear_active(row_id, run_id)
