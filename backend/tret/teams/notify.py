"""The Teams notification sink: who gets which card, and when.

Registered with `services/notifications.register_sink` only when the bot is on.
A user receives a card only if ALL hold (`_deliverable` plus the callers'
membership/role checks): the account is active; it has an Entra identity whose
`linked_cv` still matches its credential version; that Microsoft account has an
installed personal `TeamsConversation`; the relevant preference is on; the user
is currently a member of the (non-archived) workspace; and the workspace has not
switched Teams notifications off (`Workspace.settings["teams_notifications"]
is False`).

Sends never raise out of here. A card row is created and committed BEFORE the
send (the unique constraint decides a race), then the activity id is stored; a
failed send deletes the row again.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections import Counter
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from tret.api.auth import credential_version
from tret.api.teams_auth import PROVIDER
from tret.api.workspace import ROLE_RANK
from tret.config import get_settings
from tret.db.models import (
    Approval,
    Batch,
    BatchTarget,
    Conversation,
    ExternalIdentity,
    Finding,
    Harness,
    Project,
    Run,
    TeamsCard,
    TeamsConversation,
    User,
    Workspace,
    WorkspaceMember,
)
from tret.services import notifications
from tret.teams import cards, connector
from tret.teams.prefs import effective_prefs

log = logging.getLogger("tret.teams")

MAX_APPROVAL_CARDS_PER_RUN = 3
TERMINAL_RUN_STATUSES = ("completed", "completed_without_output", "failed", "cancelled")


def register() -> None:
    notifications.register_sink(on_event)


async def on_event(db: AsyncSession, event: str, workspace_id: uuid.UUID | None, payload: dict) -> None:
    global _last_purge
    handler = _HANDLERS.get(event)
    if handler is None or workspace_id is None:
        return
    if time.monotonic() - _last_purge > 60:
        _last_purge = time.monotonic()
        async with notifications.slot():
            await purge_orphans(db)
    if event == "finding.waiting":
        await handler(db, workspace_id, payload)  # takes its own slots, never while waiting on a lock
    else:
        async with notifications.slot():
            await handler(db, workspace_id, payload)


# ── recipients ───────────────────────────────────────────────────────────────
async def _workspace(db: AsyncSession, workspace_id: uuid.UUID) -> Workspace | None:
    ws = await db.get(Workspace, workspace_id)
    if ws is None or ws.archived_at is not None:
        return None
    if (ws.settings or {}).get("teams_notifications") is False:
        return None
    return ws


async def _members(db: AsyncSession, workspace_id: uuid.UUID, min_role: str) -> list[uuid.UUID]:
    rows = (
        await db.execute(select(WorkspaceMember).where(WorkspaceMember.workspace_id == workspace_id))
    ).scalars().all()
    return [m.user_id for m in rows if ROLE_RANK.get(m.role, -1) >= ROLE_RANK[min_role]]


async def _deliverable(
    db: AsyncSession,
    user_id: uuid.UUID,
    pref: str | None,
    workspace_id: uuid.UUID,
    min_role: str = "analyst",
    *,
    need_chat: bool = True,
) -> tuple[User, TeamsConversation | None] | None:
    """Whether `user_id` may be sent (or have updated) a card about this
    workspace right now: active, a current member at `min_role` or above, a
    still-valid Entra link in an allowed tenant, the preference on (when `pref`
    is given), and, with `need_chat`, an installed personal chat."""
    member = await db.get(WorkspaceMember, (user_id, workspace_id))
    if member is None or ROLE_RANK.get(member.role, -1) < ROLE_RANK[min_role]:
        return None
    user = await db.get(User, user_id)
    if user is None or user.disabled:
        return None
    ident = (
        await db.execute(
            select(ExternalIdentity).where(
                ExternalIdentity.user_id == user.id, ExternalIdentity.provider == PROVIDER
            )
        )
    ).scalar_one_or_none()
    if ident is None or ident.linked_cv != credential_version(user):
        return None
    allowed = get_settings().teams_allowed_tenants
    if allowed and ident.tenant_id.lower() not in allowed:
        return None
    if pref is not None and not effective_prefs(ident)[pref]:
        return None
    if not need_chat:
        return user, None
    conv = (
        await db.execute(
            select(TeamsConversation).where(
                TeamsConversation.tenant_id == ident.tenant_id,
                TeamsConversation.user_object_id == ident.subject,
                TeamsConversation.conversation_type == "personal",
                TeamsConversation.installed.is_(True),
            )
        )
    ).scalar_one_or_none()
    return (user, conv) if conv is not None else None


# ── sending ──────────────────────────────────────────────────────────────────
ORPHAN_AFTER = timedelta(minutes=10)
_last_purge = float("-inf")


async def purge_orphans(db: AsyncSession) -> None:
    """Delete reserved card rows that never got an activity id (the process died
    between the reservation and the send). They would otherwise count toward the
    per-run cap and block the card for good."""
    cutoff = datetime.now(timezone.utc) - ORPHAN_AFTER
    await db.execute(
        delete(TeamsCard).where(TeamsCard.activity_id.is_(None), TeamsCard.created_at < cutoff)
    )
    await db.commit()


def _conv_tuple(conv: TeamsConversation) -> tuple[uuid.UUID, str, str]:
    return conv.id, conv.service_url, conv.conversation_id


async def _reserve(
    db: AsyncSession, kind: str, ref_id: str, user_id: uuid.UUID, conv_id: uuid.UUID, state: str
) -> uuid.UUID | None:
    """Create and commit the card row BEFORE any send: the unique constraint
    decides a race. None when the card already exists."""
    row = TeamsCard(kind=kind, ref_id=ref_id, user_id=user_id, teams_conversation_id=conv_id, state=state)
    db.add(row)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return None
    return row.id


async def _send_reserved(
    db: AsyncSession, row_id: uuid.UUID, kind: str, conv: tuple[uuid.UUID, str, str], card: dict
) -> bool:
    """Send the card for a reserved row and record the activity id; the row is
    deleted again when the send fails. No transaction is open during the send."""
    conv_id, service_url, conversation_id = conv
    try:
        activity_id = await connector.send_activity(
            service_url, conversation_id, cards.message_activity(card)
        )
    except connector.ConnectorError as exc:
        await _forget(db, row_id)
        if exc.blocked:
            await _mark_uninstalled(db, conv_id)
        else:
            log.warning("teams: %s card not sent (%s)", kind, exc.code)
        return False
    except Exception:  # noqa: BLE001
        await _forget(db, row_id)
        log.warning("teams: %s card not sent", kind, exc_info=True)
        return False
    row = await db.get(TeamsCard, row_id)
    if row is not None:
        row.activity_id = activity_id
        await db.commit()
    return True


async def _post(
    db: AsyncSession, kind: str, ref_id: str, user: User, conv: TeamsConversation, card: dict, state: str
) -> bool:
    """Reserve, send, record. True when a card went out."""
    plain = _conv_tuple(conv)
    row_id = await _reserve(db, kind, ref_id, user.id, plain[0], state)
    return row_id is not None and await _send_reserved(db, row_id, kind, plain, card)


async def _forget(db: AsyncSession, row_id: uuid.UUID) -> None:
    await db.rollback()
    await db.execute(delete(TeamsCard).where(TeamsCard.id == row_id))
    await db.commit()


async def _mark_uninstalled(db: AsyncSession, conv_id: uuid.UUID) -> None:
    await db.rollback()
    conv = await db.get(TeamsConversation, conv_id)
    if conv is not None:
        conv.installed = False
        await db.commit()


async def _update(db: AsyncSession, row: TeamsCard, card: dict, state: str) -> None:
    row_id, conv_pk, activity_id = row.id, row.teams_conversation_id, row.activity_id
    conv = await db.get(TeamsConversation, conv_pk)
    if conv is None or not activity_id:
        return
    service_url, conversation_id = conv.service_url, conv.conversation_id
    await db.rollback()  # no transaction open across the network call
    try:
        await connector.update_activity(
            service_url, conversation_id, activity_id, cards.message_activity(card)
        )
    except connector.ConnectorError as exc:
        # 404 on an update means the person deleted the message, not the app.
        if exc.code == "message_writes_blocked":
            await _mark_uninstalled(db, conv_pk)
        elif exc.code != "not_found":
            log.warning("teams: card not updated (%s)", exc.code)
            return
    except Exception:  # noqa: BLE001
        log.warning("teams: card not updated", exc_info=True)
        return
    row = await db.get(TeamsCard, row_id)
    if row is not None:
        row.state = state
        await db.commit()


# ── helpers ──────────────────────────────────────────────────────────────────
async def is_batch_run(db: AsyncSession, run: Run) -> bool:
    """A run that belongs to a batch target (batches get one digest card instead)."""
    from tret.engine.collection_tools import COLLECTION_ID_KEY, COLLECTION_TARGET_KEY

    def marked(r: Run) -> bool:
        ti = r.task_input or {}
        return bool(ti.get(COLLECTION_TARGET_KEY) or ti.get(COLLECTION_ID_KEY))

    if marked(run):
        return True
    ancestor_id = run.root_run_id or run.parent_run_id
    ancestor = await db.get(Run, ancestor_id) if ancestor_id else None
    return ancestor is not None and marked(ancestor)


def finding_title(f: Finding) -> str:
    subject = f.subject if isinstance(f.subject, dict) else {}
    if f.schema_slug == "connected_write" and subject.get("filename"):
        return f"Write {subject['filename']}"
    if f.schema_slug == "draft_section":
        return f"Section {subject.get('section', '')} of {subject.get('deliverable', '')}".strip()
    if subject.get("title"):
        return str(subject["title"])
    parts = [str(v) for v in subject.values() if isinstance(v, (str, int, float))]
    return " / ".join(parts) or f.schema_slug.replace("_", " ")


def _label(slug: str) -> str:
    return slug.replace("_", " ")


async def _workspace_of_finding(db: AsyncSession, f: Finding) -> uuid.UUID | None:
    project = await db.get(Project, f.project_id)
    return project.workspace_id if project is not None else None


# ── events ───────────────────────────────────────────────────────────────────
# One handler per root run at a time, so "count the cards already sent, then send
# one more" cannot interleave. Entries are removed when nobody is using them.
_root_locks: dict[uuid.UUID, list] = {}


@asynccontextmanager
async def _root_lock(root_id: uuid.UUID):
    entry = _root_locks.get(root_id)
    if entry is None:
        entry = _root_locks[root_id] = [asyncio.Lock(), 0]
    entry[1] += 1
    try:
        async with entry[0]:
            yield
    finally:
        entry[1] -= 1
        if entry[1] == 0:
            _root_locks.pop(root_id, None)


async def _on_finding_waiting(db: AsyncSession, workspace_id: uuid.UUID, payload: dict) -> None:
    async with notifications.slot():
        prepared = await _prepare_waiting(db, workspace_id, payload["finding_id"])
    if prepared is None:
        return
    root_id, fid, details = prepared
    # Reserve under the per-root lock (it holds no slot while waiting, and no
    # network call happens inside it); send after it is released.
    async with _root_lock(root_id):
        async with notifications.slot():
            jobs = await _reserve_waiting(db, workspace_id, root_id, fid, details)
    for row_id, kind, conv, card in jobs:
        async with notifications.slot():
            if await _send_reserved(db, row_id, kind, conv, card) and kind == "approval":
                await _recheck_decided(db, workspace_id, fid, row_id)


async def _prepare_waiting(db: AsyncSession, workspace_id: uuid.UUID, finding_id) -> tuple | None:
    f = await db.get(Finding, finding_id)
    if f is None or f.status != "draft":
        return None
    run = await db.get(Run, f.run_id)
    if run is None or await is_batch_run(db, run):
        return None
    if await _workspace_of_finding(db, f) != workspace_id:
        return None
    ws = await _workspace(db, workspace_id)
    if ws is None:
        return None
    author = await db.get(User, run.created_by) if run.created_by else None
    harness = await db.get(Harness, run.harness_id)
    details = {
        "ws_name": ws.name,
        "run_author": run.created_by,
        "title": finding_title(f),
        "label": _label(f.schema_slug),
        "review_in_app": f.schema_slug in cards.REVIEW_IN_APP_SCHEMAS,
        "author_name": author.display_name if author else "tret",
        "agent_name": harness.name if harness else "agent",
    }
    root_id = run.root_run_id or run.parent_run_id or run.id
    fid = f.id  # plain values only: the rollback expires every ORM object
    await db.rollback()  # end this read transaction
    return root_id, fid, details


async def _reserve_waiting(
    db: AsyncSession, workspace_id: uuid.UUID, root_id: uuid.UUID, fid: uuid.UUID, d: dict
) -> list[tuple]:
    """Under the root lock: re-check the finding, count the cards this person
    already holds for the whole run tree, and reserve (commit) the rows to send."""
    settings = get_settings()
    await purge_orphans(db)
    current = await db.get(Finding, fid, populate_existing=True)
    if current is None or current.status != "draft":
        return []
    # Every finding in the root run's tree (children and grandchildren included).
    tree = select(Run.id).where(
        or_(Run.id == root_id, Run.root_run_id == root_id, Run.parent_run_id == root_id)
    )
    tree_findings = [
        str(x) for x in (await db.execute(select(Finding.id).where(Finding.run_id.in_(tree)))).scalars().all()
    ]
    jobs: list[tuple] = []
    for user_id in await _members(db, workspace_id, "approver"):
        if user_id == d["run_author"]:
            continue
        target = await _deliverable(db, user_id, "approvals", workspace_id, "approver")
        if target is None:
            continue
        user, conv = target
        uid, plain = user.id, _conv_tuple(conv)
        sent = (
            await db.execute(
                select(TeamsCard.id).where(
                    TeamsCard.kind == "approval",
                    TeamsCard.user_id == uid,
                    TeamsCard.ref_id.in_(tree_findings),
                )
            )
        ).scalars().all()
        if len(sent) >= MAX_APPROVAL_CARDS_PER_RUN:
            # One overflow card per (root run, person); the unique row makes it once.
            row_id = await _reserve(db, "overflow", str(root_id), uid, plain[0], "sent")
            if row_id is not None:
                jobs.append((row_id, "overflow", plain, cards.overflow_card(
                    d["ws_name"], cards.open_link(settings, "/approvals"))))
            continue
        row_id = await _reserve(db, "approval", str(fid), uid, plain[0], "open")
        if row_id is not None:
            card = cards.approval_card(
                d["title"], d["label"], d["ws_name"], d["author_name"], d["agent_name"],
                cards.open_link(settings, cards.finding_path(fid)), fid,
                review_in_app=d["review_in_app"],
            )
            jobs.append((row_id, "approval", plain, card))
    return jobs


async def _recheck_decided(db: AsyncSession, workspace_id: uuid.UUID, fid, row_id) -> None:
    """The finding may have been decided between the reservation and the send, when
    no card could be updated yet: if so, turn the card just sent into the decided one."""
    f = await db.get(Finding, fid, populate_existing=True)
    if f is None or f.status == "draft":
        return
    approval = (
        await db.execute(
            select(Approval).where(Approval.finding_id == fid).order_by(Approval.created_at.desc())
        )
    ).scalars().first()
    ws = await db.get(Workspace, workspace_id)
    if approval is None or ws is None:
        return
    who = await db.get(User, approval.approver_id)
    card = decided_card_for(f, ws.name, approval, who.display_name if who else "someone")
    row = await db.get(TeamsCard, row_id)
    if row is not None and row.activity_id:
        await _update(db, row, card, "decided")


async def _on_finding_decided(db: AsyncSession, workspace_id: uuid.UUID, payload: dict) -> None:
    fid = payload["finding_id"]
    rows = (
        await db.execute(
            select(TeamsCard).where(
                TeamsCard.kind == "approval",
                TeamsCard.ref_id == str(fid),
                TeamsCard.state == "open",
                # A row with no activity id is still being sent: `_recheck_decided`
                # turns it into the decided card right after the send.
                TeamsCard.activity_id.is_not(None),
            )
        )
    ).scalars().all()
    if not rows:
        return
    f = await db.get(Finding, fid)
    approval = (
        await db.execute(
            select(Approval).where(Approval.finding_id == fid).order_by(Approval.created_at.desc())
        )
    ).scalars().first()
    if f is None or approval is None:
        return
    ws = await _workspace(db, workspace_id)
    if ws is None:
        return
    who = await db.get(User, approval.approver_id)
    card = decided_card_for(f, ws.name, approval, who.display_name if who else "someone")
    holders = [(r.id, r.user_id) for r in rows]
    for row_id, holder in holders:
        # A card in the chat of someone who is no longer entitled is left alone.
        if await _deliverable(db, holder, None, workspace_id, "approver", need_chat=False) is None:
            continue
        row = await db.get(TeamsCard, row_id)
        if row is not None:
            await _update(db, row, card, "decided")


def decided_card_for(f: Finding, workspace_name: str, approval: Approval, approver_name: str) -> dict:
    when = approval.created_at.strftime("%Y-%m-%d %H:%M UTC") if approval.created_at else ""
    return cards.decided_card(
        finding_title(f), workspace_name, approval.action, approver_name, when,
        cards.open_link(get_settings(), cards.finding_path(f.id)),
    )


async def _on_run_settled(db: AsyncSession, workspace_id: uuid.UUID, payload: dict) -> None:
    from tret.teams import chat

    run_id = payload["run_id"]
    # A run started from the Teams chat: its answer is delivered in that chat.
    # With no live bridge (the process restarted mid-run) deliver it here; with
    # one, the bridge does. Either way there is no extra "run finished" card.
    started_here = (
        await db.execute(select(TeamsConversation).where(TeamsConversation.active_run_id == str(run_id)))
    ).scalar_one_or_none()
    if started_here is not None:
        if str(run_id) not in chat.live_bridges():
            await chat.interrupted_run(db, started_here, run_id)
        return
    if chat.was_started_from_teams(run_id):
        return
    run = await db.get(Run, payload["run_id"])
    if (
        run is None
        or run.parent_run_id is not None
        or run.conversation_id is None
        or run.created_by is None
        or run.status not in TERMINAL_RUN_STATUSES
        or await is_batch_run(db, run)
    ):
        return
    ws = await _workspace(db, workspace_id)
    if ws is None:
        return
    target = await _deliverable(db, run.created_by, "run_finished", workspace_id)
    if target is None:
        return
    user, conv = target
    session = await db.get(Conversation, run.conversation_id)
    settings = get_settings()
    card = cards.run_card(
        session.title if session else "chat", ws.name, run.status,
        cards.open_link(settings, cards.session_path(run.conversation_id)),
    )
    await _post(db, "run", str(run.id), user, conv, card, "sent")


async def _on_batch_settled(db: AsyncSession, workspace_id: uuid.UUID, payload: dict) -> None:
    c = await db.get(Batch, payload["collection_id"])
    if c is None or c.workspace_id != workspace_id:
        return
    # The batch as it is NOW, whatever order the events arrive in.
    status = c.status
    if status not in ("review", "gate", "completed"):
        return
    ws = await _workspace(db, workspace_id)
    if ws is None:
        return
    # New cards: the creator, plus approvers while something waits for them.
    wanted: list[uuid.UUID] = [c.created_by] if c.created_by else []
    if status in ("review", "gate"):
        wanted += [u for u in await _members(db, workspace_id, "approver") if u not in wanted]
    counts = Counter(
        (await db.execute(select(BatchTarget.status).where(BatchTarget.collection_id == c.id))).scalars().all()
    )
    card = cards.batch_card(
        c.name, ws.name, status, dict(counts), cards.open_link(get_settings(), cards.batch_path(c.id))
    )
    batch_ref = str(c.id)
    # Everyone who already holds this batch's card gets it updated (so a card
    # that said "waiting for review" stops saying it), whoever is in `wanted`.
    existing = {
        r.user_id: r.id
        for r in (
            await db.execute(select(TeamsCard).where(TeamsCard.kind == "batch", TeamsCard.ref_id == batch_ref))
        ).scalars().all()
    }
    for user_id in dict.fromkeys([*existing, *wanted]):
        if user_id in existing:
            if await _deliverable(db, user_id, None, workspace_id, need_chat=False) is None:
                continue
            row = await db.get(TeamsCard, existing[user_id])
            if row is not None:
                await _update(db, row, card, "sent")
            continue
        target = await _deliverable(db, user_id, "batch_finished", workspace_id)
        if target is not None:
            await _post(db, "batch", batch_ref, target[0], target[1], card, "sent")


_HANDLERS = {
    "finding.waiting": _on_finding_waiting,
    "finding.decided": _on_finding_decided,
    "run.settled": _on_run_settled,
    "batch.settled": _on_batch_settled,
}
