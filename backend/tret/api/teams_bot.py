"""The Teams bot's messaging endpoint: `POST /api/teams/messages`.

Mounted only when `teams_auth.teams_bot_enabled`. Microsoft posts every activity
here (installs, messages, card button clicks). Order of work, none skippable:

1. refuse oversize bodies (413) before parsing; the body must be a JSON object;
2. `connector.verify_bot_request` (JWT, endorsements, service URL) before the
   payload's content is used for anything;
3. tenant allowlist (`TRET_TEAMS_ALLOWED_TENANTS`): other tenants get a bare 200;
4. only one-to-one chats are served; channels and group chats are ignored;
5. identity is `(tenant id, from.aadObjectId)`, never a name or an email.

A card button click is a decision by a person: the clicker is resolved to a tret
user and their CURRENT workspace role is checked at click time. Holding the card
grants nothing. The decision itself is `api/findings.py::_decide`, the same code
the app's route uses.
"""
from __future__ import annotations

import json
import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from tret.api.auth import credential_version
from tret.api.teams_auth import _find_identity, teams_chat_enabled
from tret.api.workspace import ROLE_RANK
from tret.config import get_settings
from tret.db.engine import get_db
from tret.db.models import (
    Approval,
    Finding,
    Project,
    Run,
    TeamsConversation,
    User,
    Workspace,
    WorkspaceMember,
)
from tret.teams import cards, connector
from tret.teams.notify import decided_card_for, is_batch_run

log = logging.getLogger("tret.teams")

router = APIRouter(prefix="/api/teams", tags=["teams"])

MAX_BODY_BYTES = 262144
MAX_NOTE_CHARS = 2000

_NOT_LINKED = "Connect your tret account in the tret tab first."
_NO_PERMISSION = "You don't have permission to decide this."
_REVIEW_IN_APP = "Open tret to review this one."
_FAILED = "Could not record the decision. Open tret to try again."
_MESSAGE_TYPE = "application/vnd.microsoft.activity.message"


def _message_response(text: str) -> dict:
    return {"statusCode": 200, "type": _MESSAGE_TYPE, "value": text}


def _card_response(card: dict) -> dict:
    return {"statusCode": 200, "type": cards.CARD_CONTENT_TYPE, "value": card}


async def _read_limited(request: Request) -> bytes:
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise HTTPException(413, "Request too large")
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            raise HTTPException(413, "Request too large")
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/messages")
async def messages(request: Request, db: AsyncSession = Depends(get_db)):
    raw = await _read_limited(request)
    try:
        activity = json.loads(raw)
    except (ValueError, RecursionError):
        raise HTTPException(400, "Body must be a JSON object") from None
    if not isinstance(activity, dict):
        raise HTTPException(400, "Body must be a JSON object")

    settings = get_settings()
    await connector.verify_bot_request(request.headers.get("Authorization"), activity, settings)

    tenant = _tenant_of(activity)
    if settings.teams_allowed_tenants and (tenant or "") not in settings.teams_allowed_tenants:
        return JSONResponse({})
    conversation = activity.get("conversation") if isinstance(activity.get("conversation"), dict) else {}
    # Message-extension invokes arrive from ANY kind of conversation. They are
    # handled before the personal-only filter and never create a conversation row.
    if activity.get("type") == "invoke" and str(activity.get("name") or "").startswith(
        ("composeExtension/", "composeExtensions/")
    ):
        from tret.api.teams_auth import teams_message_action_enabled

        sender = activity.get("from") if isinstance(activity.get("from"), dict) else {}
        object_id = sender.get("aadObjectId")
        if not (teams_message_action_enabled(settings) and tenant and isinstance(object_id, str) and object_id.strip()):
            return JSONResponse({})
        from tret.services import lifecycle
        from tret.teams import message_action

        return JSONResponse(
            await message_action.handle_invoke(
                db, activity, (tenant, object_id.strip().lower()),
                draining=lifecycle.is_draining(request.app),
            )
        )
    if conversation.get("conversationType") != "personal":
        return JSONResponse({})
    sender = activity.get("from") if isinstance(activity.get("from"), dict) else {}
    object_id = sender.get("aadObjectId")
    if not (tenant and isinstance(object_id, str) and object_id.strip()):
        return JSONResponse({})
    who = (tenant, object_id.strip().lower())

    conv_row, created_or_revived = await _upsert_conversation(db, who, activity, conversation, sender)
    handler = _ACTIVITY_HANDLERS.get(str(activity.get("type")))
    if handler is None:
        return JSONResponse({})
    result = await handler(db, activity, who, conv_row, created_or_revived, request)
    return JSONResponse(result if result is not None else {})


def _tenant_of(activity: dict) -> str | None:
    channel_data = activity.get("channelData") if isinstance(activity.get("channelData"), dict) else {}
    tenant = channel_data.get("tenant") if isinstance(channel_data.get("tenant"), dict) else {}
    conv = activity.get("conversation") if isinstance(activity.get("conversation"), dict) else {}
    value = tenant.get("id") or conv.get("tenantId")
    return value.strip().lower() if isinstance(value, str) and value.strip() else None


async def _upsert_conversation(
    db: AsyncSession, who: tuple[str, str], activity: dict, conversation: dict, sender: dict
) -> tuple[TeamsConversation | None, bool]:
    conv_id, service_url = conversation.get("id"), activity.get("serviceUrl")
    if not (isinstance(conv_id, str) and conv_id and isinstance(service_url, str)):
        return None, False
    row = (
        await db.execute(
            select(TeamsConversation).where(
                TeamsConversation.tenant_id == who[0],
                TeamsConversation.user_object_id == who[1],
                TeamsConversation.conversation_type == "personal",
            )
        )
    ).scalar_one_or_none()
    teams_user_id = sender.get("id") if isinstance(sender.get("id"), str) else None
    if row is None:
        row = TeamsConversation(
            tenant_id=who[0], user_object_id=who[1], teams_user_id=teams_user_id,
            conversation_id=conv_id, service_url=service_url, conversation_type="personal",
            installed=not (activity.get("type") == "installationUpdate" and activity.get("action") == "remove"),
        )
        db.add(row)
        try:
            await db.commit()
            return row, True
        except IntegrityError:
            # Two first activities arrived together: the other one won the insert.
            await db.rollback()
            row = (
                await db.execute(
                    select(TeamsConversation).where(
                        TeamsConversation.tenant_id == who[0],
                        TeamsConversation.user_object_id == who[1],
                        TeamsConversation.conversation_type == "personal",
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                return None, False
    # An installationUpdate "remove" must not flip the flag back on here.
    revived = False
    if activity.get("type") == "installationUpdate" and activity.get("action") == "remove":
        row.installed = False
    elif not row.installed:
        row.installed, revived = True, True
    row.conversation_id, row.service_url = conv_id, service_url
    row.teams_user_id = teams_user_id or row.teams_user_id
    await db.commit()
    return row, revived


# ── activity handlers ────────────────────────────────────────────────────────
async def _linked_label(db: AsyncSession, who: tuple[str, str]) -> tuple[bool, str | None]:
    ident = await _find_identity(db, *who)
    if ident is None:
        return False, None
    user = await db.get(User, ident.user_id)
    ok = user is not None and not user.disabled and ident.linked_cv == credential_version(user)
    # The tret account, not the Microsoft sign-in name: that is what they know it as.
    return ok, ((user.display_name or user.email) if user is not None else None)


async def _reply(db: AsyncSession, conv: TeamsConversation | None, card: dict) -> None:
    if conv is None:
        return
    service_url, conversation_id = conv.service_url, conv.conversation_id
    await db.rollback()  # no transaction open across the network call
    try:
        await connector.send_activity(service_url, conversation_id, cards.message_activity(card))
    except Exception:  # noqa: BLE001 - a reply that cannot be sent must not fail the webhook
        log.warning("teams: reply not sent", exc_info=True)


async def _welcome(db, conv, who) -> None:
    linked, label = await _linked_label(db, who)
    settings = get_settings()
    await _reply(
        db, conv,
        cards.welcome_card(linked, label, cards.open_link(settings, "/"), chat=teams_chat_enabled(settings)),
    )


async def _on_installation_update(db, activity, who, conv, fresh, request):
    if activity.get("action") == "add" and fresh:
        await _welcome(db, conv, who)
    return None


async def _on_conversation_update(db, activity, who, conv, fresh, request):
    recipient = (activity.get("recipient") or {}).get("id")
    added = activity.get("membersAdded")
    bot_added = isinstance(added, list) and any(
        isinstance(m, dict) and recipient and m.get("id") == recipient for m in added
    )
    if bot_added and fresh:
        await _welcome(db, conv, who)
    return None


async def _on_message(db, activity, who, conv, fresh, request):
    if conv is not None and teams_chat_enabled(get_settings()):
        from tret.services import lifecycle
        from tret.teams import chat

        await chat.handle_message(
            db, activity, who, conv, is_draining=lambda: lifecycle.is_draining(request.app)
        )
        return None
    text = (
        "This chat sends you tret notifications and approval requests. "
        "Use the tret tab to work with your agents."
    )
    await _reply(
        db,
        conv,
        {**cards.notice_card(text), "actions": [{"type": "Action.OpenUrl", "title": "Open tret",
                                                  "url": cards.open_link(get_settings(), "/")}]},
    )
    return None


async def _on_invoke(db, activity, who, conv, fresh, request):
    handler = _INVOKE_HANDLERS.get(str(activity.get("name")))
    return await handler(db, activity, who, conv) if handler is not None else {}


async def _card_action(
    db: AsyncSession, activity: dict, who: tuple[str, str], conv: TeamsConversation | None = None
) -> dict:
    value = activity.get("value") if isinstance(activity.get("value"), dict) else {}
    action = value.get("action") if isinstance(value.get("action"), dict) else {}
    verb = action.get("verb")
    data = action.get("data") if isinstance(action.get("data"), dict) else {}
    if verb in ("chat.workspace", "chat.stop"):
        if not teams_chat_enabled(get_settings()):
            return {}
        from tret.teams import chat

        return await chat.handle_card_action(db, verb, data, who, conv)
    if verb not in ("finding.approve", "finding.reject"):
        return {}
    decision = "approve" if verb == "finding.approve" else "reject"

    ident = await _find_identity(db, *who)
    user = await db.get(User, ident.user_id) if ident is not None else None
    if user is None or user.disabled or ident.linked_cv != credential_version(user):
        return _message_response(_NOT_LINKED)
    user_id, user_name = user.id, user.display_name

    try:
        finding_id = uuid.UUID(str(data.get("finding_id")))
    except ValueError:
        return _message_response(_NO_PERMISSION)
    f = await db.get(Finding, finding_id)
    project = await db.get(Project, f.project_id) if f is not None else None
    ws = await db.get(Workspace, project.workspace_id) if project is not None else None
    member = (
        await db.get(WorkspaceMember, (user_id, ws.id)) if ws is not None else None
    )  # composite primary key (user_id, workspace_id)
    if (
        ws is None
        or ws.archived_at is not None
        or (ws.settings or {}).get("teams_notifications") is False
        or member is None
        or ROLE_RANK.get(member.role, -1) < ROLE_RANK["approver"]
    ):
        return _message_response(_NO_PERMISSION)
    workspace_id, ws_name = ws.id, ws.name

    # Findings that are reviewed in tret (see `cards.REVIEW_IN_APP_SCHEMAS`) and
    # anything a batch run produced are never decided with one click here.
    run = await db.get(Run, f.run_id)
    if f.schema_slug in cards.REVIEW_IN_APP_SCHEMAS or (
        run is not None and await is_batch_run(db, run)
    ):
        return _message_response(_REVIEW_IN_APP)

    if f.status != "draft":
        return await _current_state_card(db, finding_id, ws_name)

    note = data.get("note")
    note = note.strip()[:MAX_NOTE_CHARS] if isinstance(note, str) and note.strip() else None
    from tret.api import findings as findings_api  # lazy: heavy module

    try:
        await findings_api._decide(
            db, finding_id, decision, note,
            approver_id=user_id, approver_name=user_name, workspace_id=workspace_id,
            purpose="review", channel="teams",
        )
    except HTTPException as exc:
        await db.rollback()
        if exc.status_code == 409:
            return await _current_state_card(db, finding_id, ws_name)
        log.warning("teams: decision refused for finding %s: %s", finding_id, exc.status_code)
        return _message_response(_FAILED)
    except Exception:  # noqa: BLE001
        await db.rollback()
        log.exception("teams: decision failed for finding %s", finding_id)
        return _message_response(_FAILED)
    await findings_api._notify_collections_decided(db, [finding_id])
    log.info("teams card decision: finding=%s user=%s action=%s channel=teams", finding_id, user_id, decision)
    return await _current_state_card(db, finding_id, ws_name)


async def _current_state_card(db: AsyncSession, finding_id: uuid.UUID, ws_name: str) -> dict:
    f = await db.get(Finding, finding_id, populate_existing=True)
    approval = (
        await db.execute(
            select(Approval).where(Approval.finding_id == finding_id).order_by(Approval.created_at.desc())
        )
    ).scalars().first()
    if f is None or approval is None:
        status = f.status if f is not None else "unavailable"
        return _card_response(cards.notice_card(f"This finding is {status}."))
    who = await db.get(User, approval.approver_id)
    return _card_response(decided_card_for(f, ws_name, approval, who.display_name if who else "someone"))


_ACTIVITY_HANDLERS = {
    "installationUpdate": _on_installation_update,
    "conversationUpdate": _on_conversation_update,
    "message": _on_message,
    "invoke": _on_invoke,
}
_INVOKE_HANDLERS = {"adaptiveCard/action": _card_action}
