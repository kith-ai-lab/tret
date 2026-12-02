"""The Teams bot (tret/api/teams_bot.py, tret/teams/*, services/notifications.py).

Same shape as test_teams_auth.py: a real sqlite database, RSA keys signed
locally, Microsoft endpoints mocked with respx. Nothing here talks to Teams.
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import httpx
import pytest
import respx
from authlib.jose import jwt as jose_jwt
from sqlalchemy import select

from tests.test_teams_auth import (
    _OTHER_KEY,
    _RSA_KEY,
    OID,
    CLIENT_ID,
    OID2,
    TENANT,
    World,
    _b64,
    _bearer,
    _build_client,
    _cookie_for,
    _jwks,
    _linked_session,
    _reset,
)
from tret.api import teams_auth
from tret.config import Settings, get_settings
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
    WorkspaceMember,
)
from tret.services import notifications
from tret.teams import connector, notify

BOT_APP = "bbbbbbbb-0000-4000-8000-0000000000b1"
BOT_KID = "bot-kid"
OID3 = "44444444-3333-4333-8333-333333333333"
SERVICE = "https://smba.trafficmanager.net/amer/"
BOT_ID = "28:bot-id"
SEND_RE = r"https://smba\.trafficmanager\.net/amer/v3/conversations/.*/activities$"
SEND_UPDATE_RE = r"https://smba\.trafficmanager\.net/amer/v3/conversations/.*/activities/.+"


def _bot_jwks(key=_RSA_KEY, endorsements=("msteams",)) -> dict:
    out = _jwks(key, kid=BOT_KID)
    out["keys"][0]["endorsements"] = list(endorsements)
    return out


def _bot_token(*, key=_RSA_KEY, alg="RS256", **claims) -> str:
    now = int(time.time())
    payload = {
        "iss": connector.BOT_ISSUER, "aud": BOT_APP, "serviceurl": SERVICE,
        "nbf": now - 10, "exp": now + 300,
    }
    payload.update(claims)
    return jose_jwt.encode({"alg": alg, "kid": BOT_KID}, payload, key).decode("ascii")


def _activity(type_="message", *, oid=OID, conv="a:conv1", **extra) -> dict:
    out = {
        "type": type_, "channelId": "msteams", "serviceUrl": SERVICE,
        "from": {"id": "29:teams-user", "aadObjectId": oid},
        "recipient": {"id": BOT_ID},
        "conversation": {"id": conv, "conversationType": "personal", "tenantId": TENANT},
        "channelData": {"tenant": {"id": TENANT}},
    }
    out.update(extra)
    return out


def _post(client, activity, token=None, *, content=None):
    headers = {"Authorization": f"Bearer {token or _bot_token()}"} if token != "" else {}
    return client.post(
        "/api/teams/messages",
        content=content if content is not None else json.dumps(activity),
        headers={**headers, "Content-Type": "application/json"},
    )


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    yield w
    w.run(w.engine.dispose())


@pytest.fixture
def ms():
    """Every Microsoft endpoint the bot touches."""
    with respx.mock(assert_all_called=False) as mock:
        mock.get(teams_auth.ENTRA_JWKS_URL).mock(return_value=httpx.Response(200, json=_jwks(_RSA_KEY)))
        mock.jwks = mock.get(connector.BOT_JWKS_URL).mock(
            return_value=httpx.Response(200, json=_bot_jwks())
        )
        mock.token = mock.post(url__regex=r"https://login\.microsoftonline\.com/.+/oauth2/v2\.0/token").mock(
            return_value=httpx.Response(200, json={"access_token": "bot-token", "expires_in": 3600})
        )
        counter = iter(range(1, 10_000))
        mock.send = mock.post(url__regex=SEND_RE).mock(
            side_effect=lambda req: httpx.Response(200, json={"id": f"act-{next(counter)}"})
        )
        mock.update = mock.put(url__regex=SEND_UPDATE_RE).mock(
            return_value=httpx.Response(200, json={"id": "x"})
        )
        yield mock


def _bot_client(world, monkeypatch, **env):
    for name in ("SECRET", "APP_ID", "TENANT_ID", "SERVICE_HOSTS"):
        monkeypatch.delenv(f"TRET_TEAMS_BOT_{name}", raising=False)
    monkeypatch.delenv("TRET_TEAMS_MANIFEST_ID", raising=False)
    notifications.clear_sinks()
    connector.reset_state()
    from tret.teams import chat as _chat

    _chat._seen.clear()  # redelivery memory and live-run marks belong to one test
    _chat._live.clear()
    _chat._starting.clear()
    base = {"TEAMS_BOT_SECRET": "test-secret", "TEAMS_BOT_APP_ID": BOT_APP, "TEAMS_BOT_TENANT_ID": TENANT}
    base.update(env)
    return _build_client(world, monkeypatch, **base)


@pytest.fixture
def client(world, monkeypatch, ms):
    c = _bot_client(world, monkeypatch)
    yield c
    _reset()
    notifications.clear_sinks()
    connector.reset_state()


@pytest.fixture
def events(monkeypatch):
    """Record emitted events instead of scheduling the sink's background task."""
    seen: list[tuple] = []
    monkeypatch.setattr(notifications, "emit", lambda event, *, workspace_id, **p: seen.append((event, workspace_id, p)))
    return seen


# ── a small world of people, findings and cards ──────────────────────────────
class Scene:
    def __init__(self, world: World):
        self.w = world
        self.author = world.add_user("author@example.com")
        self.ws = world.add_workspace(self.author, role="admin")
        self.a = self.person("a@example.com", "approver", OID)
        self.b = self.person("b@example.com", "approver", OID2)
        self.c = self.person("c@example.com", "analyst", OID3)
        self.d = self.person("d@example.com", "approver", None)  # never linked
        self.project, self.harness = world.run(self._project())
        world.link(self.author, oid="55555555-5555-4555-8555-555555555555")
        self.conv(self.author, "55555555-5555-4555-8555-555555555555")

    def person(self, email, role, oid) -> uuid.UUID:
        uid = self.w.add_user(email)

        async def go():
            async with self.w.factory() as db:
                db.add(WorkspaceMember(user_id=uid, workspace_id=self.ws, role=role))
                await db.commit()

        self.w.run(go())
        if oid:
            self.w.link(uid, oid=oid)
            self.conv(uid, oid)
        return uid

    def conv(self, uid, oid, installed=True, service_url=SERVICE):
        async def go():
            async with self.w.factory() as db:
                db.add(TeamsConversation(
                    tenant_id=TENANT, user_object_id=oid, conversation_id=f"a:c-{oid[:4]}",
                    service_url=service_url, conversation_type="personal", installed=installed,
                ))
                await db.commit()

        self.w.run(go())

    async def _project(self):
        async with self.w.factory() as db:
            p = Project(workspace_id=self.ws, name="P")
            db.add(p)
            await db.flush()
            h = Harness(workspace_id=self.ws, name="Analyst agent")
            db.add(h)
            await db.commit()
            return p.id, h.id

    def run_with_findings(self, n=1, *, task_input=None, conversation=False, status="completed"):
        async def go():
            async with self.w.factory() as db:
                conv_id = None
                if conversation:
                    conv = Conversation(project_id=self.project, harness_id=self.harness)
                    db.add(conv)
                    await db.flush()
                    conv_id = conv.id
                run = Run(
                    project_id=self.project, harness_id=self.harness, task_type="freeform",
                    task_input=task_input or {}, status=status, created_by=self.author,
                    conversation_id=conv_id,
                )
                db.add(run)
                await db.flush()
                ids = []
                for i in range(n):
                    f = Finding(
                        run_id=run.id, project_id=self.project, schema_slug="risk_verdict",
                        subject={"deliverable": "report", "section": f"s{i}"},
                        payload={"markdown": "SECRET BODY"}, provenance={}, status="draft",
                    )
                    db.add(f)
                    await db.flush()
                    ids.append(f.id)
                await db.commit()
                return run.id, ids

        return self.w.run(go())


@pytest.fixture
def scene(world):
    return Scene(world)


def fire(world, event, ws, **payload):
    async def go():
        async with world.factory() as db:
            await notify.on_event(db, event, ws, payload)

    world.run(go())


def card_rows(world) -> list[TeamsCard]:
    async def go():
        async with world.factory() as db:
            return list((await db.execute(select(TeamsCard))).scalars().all())

    return world.run(go())


def sent_cards(ms) -> list[dict]:
    return [json.loads(c.request.content)["attachments"][0]["content"] for c in ms.send.calls]


# ── inbound authentication ───────────────────────────────────────────────────
def test_valid_request_is_accepted(client):
    assert _post(client, _activity("typing")).status_code == 200


def _none_token():
    return f"{_b64({'alg': 'none', 'kid': BOT_KID})}.{_b64({'iss': connector.BOT_ISSUER})}."


def _hs256_token():
    return jose_jwt.encode(
        {"alg": "HS256", "kid": BOT_KID},
        {"iss": connector.BOT_ISSUER, "aud": BOT_APP, "exp": int(time.time()) + 300},
        "attacker",
    ).decode()


def _no_serviceurl_token():
    now = int(time.time())
    claims = {"iss": connector.BOT_ISSUER, "aud": BOT_APP, "exp": now + 300, "nbf": now - 10}
    return jose_jwt.encode({"alg": "RS256", "kid": BOT_KID}, claims, _RSA_KEY).decode()


# Tokens are signed inside the test (a lambda per case), never at collection time:
# a long run would otherwise outlive their expiry.
TOKEN_CASES = {
    "no-bearer": (lambda: "", 401),
    "alg-none": (_none_token, 401),
    "alg-hs256": (_hs256_token, 401),
    "wrong-signing-key": (lambda: _bot_token(key=_OTHER_KEY), 401),
    "wrong-issuer": (lambda: _bot_token(iss="https://evil.example"), 401),
    "wrong-audience": (lambda: _bot_token(aud="someone-else"), 401),
    "expired": (lambda: _bot_token(exp=int(time.time()) - 1000, nbf=int(time.time()) - 2000), 401),
    "serviceurl-mismatch": (lambda: _bot_token(serviceurl="https://smba.trafficmanager.net/other/"), 403),
    "serviceurl-missing": (_no_serviceurl_token, 403),
}


@pytest.mark.parametrize("case", sorted(TOKEN_CASES))
def test_inbound_token_matrix(client, case):
    make, status = TOKEN_CASES[case]
    assert _post(client, _activity(), make()).status_code == status


def test_the_audience_is_compared_case_insensitively(world, monkeypatch, ms):
    c = _bot_client(world, monkeypatch, TEAMS_BOT_APP_ID="", TEAMS_CLIENT_ID=CLIENT_ID.upper())
    try:
        token = _bot_token(aud=CLIENT_ID)
        assert _post(c, _activity("typing"), token).status_code == 200
        assert _post(c, _activity("typing"), _bot_token(aud=CLIENT_ID.upper())).status_code == 200
    finally:
        _reset()


def test_a_key_without_an_endorsements_field_is_refused(client, ms):
    jwks = _bot_jwks()
    del jwks["keys"][0]["endorsements"]
    ms.jwks.mock(return_value=httpx.Response(200, json=jwks))
    assert _post(client, _activity()).status_code == 403


def test_endorsing_slack_does_not_let_a_slack_activity_in(client, ms):
    ms.jwks.mock(return_value=httpx.Response(200, json=_bot_jwks(endorsements=("msteams", "slack"))))
    assert _post(client, _activity(channelId="slack")).status_code == 403


def test_an_unreadable_key_document_is_503_and_cached_negatively(client, ms):
    ms.jwks.mock(return_value=httpx.Response(200, text="<html>not json</html>"))
    assert _post(client, _activity()).status_code == 503
    assert _post(client, _activity()).status_code == 503
    assert ms.jwks.call_count == 1
    ms.jwks.mock(return_value=httpx.Response(200, json={"keys": "nope"}))
    connector.reset_state()
    assert _post(client, _activity()).status_code == 503


def test_a_cold_cache_under_concurrency_fetches_the_keys_once(client, ms):
    async def go():
        settings = get_settings()
        header = f"Bearer {_bot_token()}"
        await asyncio.gather(
            *(connector.verify_bot_request(header, _activity(), settings) for _ in range(6))
        )

    asyncio.run(go())
    assert ms.jwks.call_count == 1


def test_service_url_claim_is_matched_case_insensitively_and_ignores_trailing_slash(client):
    # claim name `serviceUrl` (camel case) with no trailing slash still matches
    t = jose_jwt.encode(
        {"alg": "RS256", "kid": BOT_KID},
        {"iss": connector.BOT_ISSUER, "aud": BOT_APP, "serviceUrl": SERVICE.rstrip("/"),
         "exp": int(time.time()) + 300}, _RSA_KEY,
    ).decode()
    assert _post(client, _activity(), t).status_code == 200


def test_channel_must_be_msteams(client):
    assert _post(client, _activity(channelId="slack")).status_code == 403


def test_key_without_the_endorsement_is_refused(client, ms):
    ms.jwks.mock(return_value=httpx.Response(200, json=_bot_jwks(endorsements=("webchat",))))
    assert _post(client, _activity()).status_code == 403


@pytest.mark.parametrize(
    "url", ["https://evil.example/amer/", "http://smba.trafficmanager.net/amer/",
            "https://user:pw@smba.trafficmanager.net/amer/", "https://smba.trafficmanager.net:8443/amer/"]
)
def test_service_url_must_be_an_allowed_https_host(client, url):
    token = _bot_token(serviceurl=url)
    assert _post(client, _activity(serviceUrl=url), token).status_code == 403


def test_oversize_body_is_refused_before_parsing(client):
    assert _post(client, None, content="x" * 262145).status_code == 413


def test_body_must_be_a_json_object(client):
    assert _post(client, None, content="[1]").status_code == 400
    assert _post(client, None, content="nope").status_code == 400


def test_jwks_unreachable_is_503(client, ms):
    ms.jwks.mock(return_value=httpx.Response(500))
    assert _post(client, _activity()).status_code == 503


def test_unknown_kid_refetches_at_most_once_a_minute(client, ms):
    t = jose_jwt.encode({"alg": "RS256", "kid": "rotated"}, {"iss": connector.BOT_ISSUER}, _RSA_KEY).decode()
    for _ in range(3):
        assert _post(client, _activity(), t).status_code == 401
    assert ms.jwks.call_count == 2  # the first load, then one refetch


# ── feature off ──────────────────────────────────────────────────────────────
def test_bot_is_off_without_a_secret(world, monkeypatch, ms):
    c = _bot_client(world, monkeypatch, TEAMS_BOT_SECRET="")
    try:
        assert c.post("/api/teams/messages", json={}).status_code == 404
        assert not notifications.has_sinks()
        assert c.get("/api/auth/config").json()["teams_bot_enabled"] is False
        assert ms.token.call_count == 0
    finally:
        _reset()


def test_bot_on_registers_the_sink(client):
    assert notifications.has_sinks()
    assert client.get("/api/auth/config").json()["teams_bot_enabled"] is True


def test_service_hosts_setting_rejects_non_hostnames():
    for bad in ("https://x.example", "*.example.com", "a.example/path", "host:443"):
        with pytest.raises(ValueError):
            Settings(teams_bot_service_hosts=bad)
    assert Settings(teams_bot_service_hosts="").teams_bot_service_hosts == ["smba.trafficmanager.net"]


# ── install, welcome, remove ─────────────────────────────────────────────────
def _conversations(world) -> list[TeamsConversation]:
    async def go():
        async with world.factory() as db:
            return list((await db.execute(select(TeamsConversation))).scalars().all())

    return world.run(go())


def test_install_creates_the_conversation_and_welcomes_once(client, world, ms):
    activity = _activity("conversationUpdate", membersAdded=[{"id": BOT_ID}])
    assert _post(client, activity).status_code == 200
    assert _post(client, activity).status_code == 200
    [row] = _conversations(world)
    assert (row.tenant_id, row.user_object_id, row.installed) == (TENANT, OID, True)
    assert len(ms.send.calls) == 1
    request = ms.send.calls[0].request
    assert request.url.host == "smba.trafficmanager.net"
    assert request.url.raw_path.decode().endswith("/v3/conversations/a%3Aconv1/activities")
    assert request.headers["Authorization"] == "Bearer bot-token"
    text = json.dumps(sent_cards(ms)[0])
    assert "connect your account" in text


def test_welcome_for_a_linked_person_names_the_account(client, world, ms):
    world.link(world.add_user())
    _post(client, _activity("installationUpdate", action="add"))
    text = json.dumps(sent_cards(ms)[0])
    # The tret account's name, not the Microsoft sign-in name; bot only: cards, no chat.
    assert "Connected to tret as Alice. Notification and approval cards will arrive here." in text
    assert "contoso" not in text and "type help" not in text


def test_welcome_falls_back_to_the_email_and_keeps_its_dots(client, world, ms):
    uid = world.add_user("dana.example@example.com")
    world.update_user(uid, display_name="")
    world.link(uid)
    _post(client, _activity("installationUpdate", action="add"))
    text = json.dumps(sent_cards(ms)[0])
    assert "Connected to tret as dana.example@example.com. " in text and " . " not in text


def test_remove_marks_the_conversation_uninstalled(client, world, ms):
    _post(client, _activity("installationUpdate", action="add"))
    _post(client, _activity("installationUpdate", action="remove"))
    assert [r.installed for r in _conversations(world)] == [False]


def test_only_personal_chats_are_served(client, world, ms):
    a = _activity("message")
    a["conversation"]["conversationType"] = "channel"
    assert _post(client, a).status_code == 200
    assert _conversations(world) == [] and not ms.send.calls


def test_other_tenants_get_nothing(world, monkeypatch, ms):
    c = _bot_client(world, monkeypatch, TEAMS_ALLOWED_TENANTS="99999999-2222-4333-8444-555555555555")
    try:
        assert _post(c, _activity("message")).status_code == 200
        assert _conversations(world) == [] and not ms.send.calls
    finally:
        _reset()


def test_a_message_gets_a_short_notice(client, ms):
    assert _post(client, _activity("message", text="hi")).status_code == 200
    assert len(ms.send.calls) == 1


# ── outbound ─────────────────────────────────────────────────────────────────
def test_token_is_fetched_once_for_several_sends(client, ms):
    async def go():
        for _ in range(3):
            await connector.send_activity(SERVICE, "a:1", {"type": "message"})

    asyncio.run(go())
    assert ms.token.call_count == 1 and len(ms.send.calls) == 3
    assert b"test-secret" not in ms.send.calls[0].request.content


def test_token_never_goes_to_a_host_outside_the_allowlist(client, ms):
    with pytest.raises(connector.ConnectorError) as err:
        asyncio.run(connector.send_activity("https://evil.example/", "a:1", {"type": "message"}))
    assert err.value.code == "service_url_not_allowed"
    assert ms.token.call_count == 0 and not ms.send.calls


def test_429_is_retried_honouring_retry_after(client, ms, monkeypatch):
    waits = []

    async def fake_sleep(s):
        waits.append(s)

    monkeypatch.setattr(connector, "_sleep", fake_sleep)
    ms.send.mock(side_effect=[
        httpx.Response(429, headers={"Retry-After": "99"}), httpx.Response(200, json={"id": "ok"})
    ])
    assert asyncio.run(connector.send_activity(SERVICE, "a:1", {})) == "ok"
    assert waits == [connector.MAX_RETRY_AFTER]


def test_blocked_bot_is_recognised(client, ms):
    ms.send.mock(return_value=httpx.Response(403, json={"error": {"code": "MessageWritesBlocked"}}))
    with pytest.raises(connector.ConnectorError) as err:
        asyncio.run(connector.send_activity(SERVICE, "a:1", {}))
    assert err.value.blocked


# ── finding.waiting ──────────────────────────────────────────────────────────
def _owners(world, rows=None) -> set[uuid.UUID]:
    return {r.user_id for r in (rows if rows is not None else card_rows(world))}


def test_waiting_goes_to_linked_approvers_only(client, world, scene, ms):
    _, [fid] = scene.run_with_findings()
    fire(world, "finding.waiting", scene.ws, finding_id=fid)
    assert _owners(world) == {scene.a, scene.b}  # not the author, the analyst or the unlinked approver
    card = sent_cards(ms)[0]
    assert card["actions"][0]["verb"] == "finding.approve"
    assert "SECRET BODY" not in json.dumps(sent_cards(ms))
    assert all(r.state == "open" and r.activity_id for r in card_rows(world))


def test_waiting_respects_the_preference_and_the_workspace_switch(client, world, scene, ms):
    async def prefs():
        async with world.factory() as db:
            ident = (await db.execute(select(ExternalIdentity).where(ExternalIdentity.user_id == scene.a))).scalar_one()
            ident.notify_prefs = {"approvals": False}
            await db.commit()

    world.run(prefs())
    _, [fid] = scene.run_with_findings()
    fire(world, "finding.waiting", scene.ws, finding_id=fid)
    assert _owners(world) == {scene.b}

    async def switch_off():
        from tret.db.models import Workspace

        async with world.factory() as db:
            (await db.get(Workspace, scene.ws)).settings = {"teams_notifications": False}
            await db.commit()

    world.run(switch_off())
    _, [fid2] = scene.run_with_findings()
    fire(world, "finding.waiting", scene.ws, finding_id=fid2)
    assert len(card_rows(world)) == 1


def test_waiting_skips_stale_identities_and_uninstalled_chats(client, world, scene, ms):
    world.update_user(scene.a, session_epoch=5)  # credential version moved on
    async def uninstall():
        async with world.factory() as db:
            row = (await db.execute(select(TeamsConversation).where(TeamsConversation.user_object_id == OID2))).scalar_one()
            row.installed = False
            await db.commit()

    world.run(uninstall())
    _, [fid] = scene.run_with_findings()
    fire(world, "finding.waiting", scene.ws, finding_id=fid)
    assert card_rows(world) == []


def test_waiting_skips_batch_target_runs_and_decided_findings(client, world, scene, ms):
    from tret.engine.collection_tools import COLLECTION_TARGET_KEY

    _, [fid] = scene.run_with_findings(task_input={COLLECTION_TARGET_KEY: str(uuid.uuid4())})
    fire(world, "finding.waiting", scene.ws, finding_id=fid)
    _, [done] = scene.run_with_findings()

    async def approve():
        async with world.factory() as db:
            (await db.get(Finding, done)).status = "approved"
            await db.commit()

    world.run(approve())
    fire(world, "finding.waiting", scene.ws, finding_id=done)
    assert card_rows(world) == [] and not ms.send.calls


def test_a_fourth_finding_from_one_run_sends_one_overflow_card(client, world, scene, ms):
    _, ids = scene.run_with_findings(6)
    for fid in ids:
        fire(world, "finding.waiting", scene.ws, finding_id=fid)
    rows = card_rows(world)
    for uid in (scene.a, scene.b):
        mine = [r.kind for r in rows if r.user_id == uid]
        assert sorted(mine) == ["approval"] * 3 + ["overflow"]
    assert len(ms.send.calls) == 8


def test_a_failed_send_leaves_no_card_row(client, world, scene, ms):
    ms.send.mock(return_value=httpx.Response(500))
    _, [fid] = scene.run_with_findings()
    fire(world, "finding.waiting", scene.ws, finding_id=fid)
    assert card_rows(world) == []


def test_a_blocked_bot_marks_the_conversation_uninstalled(client, world, scene, ms):
    ms.send.mock(return_value=httpx.Response(403, json={"error": {"code": "MessageWritesBlocked"}}))
    _, [fid] = scene.run_with_findings()
    fire(world, "finding.waiting", scene.ws, finding_id=fid)
    installed = {r.user_object_id: r.installed for r in _conversations(world)}
    assert installed[OID] is False and installed[OID2] is False


def test_a_stored_conversation_with_a_bad_service_url_is_never_called(client, world, scene, ms):
    async def poison():
        async with world.factory() as db:
            for row in (await db.execute(select(TeamsConversation))).scalars():
                row.service_url = "https://evil.example/"
            await db.commit()

    world.run(poison())
    _, [fid] = scene.run_with_findings()
    fire(world, "finding.waiting", scene.ws, finding_id=fid)
    assert not ms.send.calls and ms.token.call_count == 0 and card_rows(world) == []


# ── card decisions ───────────────────────────────────────────────────────────
def _click(client, oid, fid, verb="finding.approve", note="looks right"):
    activity = _activity(
        "invoke", oid=oid, name="adaptiveCard/action",
        value={"action": {"type": "Action.Execute", "verb": verb, "data": {"finding_id": str(fid), "note": note}}},
    )
    return _post(client, activity)


def _approvals(world) -> list[Approval]:
    async def go():
        async with world.factory() as db:
            return list((await db.execute(select(Approval))).scalars().all())

    return world.run(go())


def _status(world, fid) -> str:
    async def go():
        async with world.factory() as db:
            return (await db.get(Finding, fid, populate_existing=True)).status

    return world.run(go())


def test_an_approver_decides_from_the_card(client, world, scene, ms, events):
    _, [fid] = scene.run_with_findings()
    fire(world, "finding.waiting", scene.ws, finding_id=fid)
    response = _click(client, OID, fid)
    assert response.status_code == 200
    body = response.json()
    assert body["statusCode"] == 200 and body["type"] == "application/vnd.microsoft.card.adaptive"
    assert "Approved by" in json.dumps(body["value"]) and "actions" in body["value"]
    assert not any(a["type"] == "Action.Execute" for a in body["value"]["actions"])
    [approval] = _approvals(world)
    assert (approval.channel, approval.action, approval.purpose, approval.note) == ("teams", "approve", "review", "looks right")
    assert approval.approver_id == scene.a and _status(world, fid) == "approved"
    # the decision announced itself; the sink then updates every open card
    assert ("finding.decided", scene.ws, {"finding_id": fid}) in events
    fire(world, "finding.decided", scene.ws, finding_id=fid)
    assert len(ms.update.calls) == 2
    assert all(r.state == "decided" for r in card_rows(world))
    assert "Approved by" in json.dumps(json.loads(ms.update.calls[0].request.content))


def test_a_rejection_is_recorded_as_one(client, world, scene, ms, events):
    _, [fid] = scene.run_with_findings()
    assert _click(client, OID, fid, "finding.reject").status_code == 200
    assert _approvals(world)[0].action == "reject" and _status(world, fid) == "rejected"


def test_an_analyst_with_the_card_payload_is_refused(client, world, scene, ms, events):
    _, [fid] = scene.run_with_findings()
    body = _click(client, OID3, fid).json()
    assert body["value"] == "You don't have permission to decide this."
    assert _approvals(world) == [] and _status(world, fid) == "draft"


def test_an_unlinked_or_stale_identity_is_refused(client, world, scene, ms, events):
    _, [fid] = scene.run_with_findings()
    assert "Connect your tret account" in _click(client, "66666666-6666-4666-8666-666666666666", fid).json()["value"]
    world.update_user(scene.a, session_epoch=9)
    assert "Connect your tret account" in _click(client, OID, fid).json()["value"]
    assert _approvals(world) == []


def test_a_member_removed_after_the_card_was_sent_is_refused(client, world, scene, ms, events):
    _, [fid] = scene.run_with_findings()

    async def remove():
        async with world.factory() as db:
            await db.delete(await db.get(WorkspaceMember, (scene.a, scene.ws)))
            await db.commit()

    world.run(remove())
    assert "permission" in _click(client, OID, fid).json()["value"]
    assert _approvals(world) == []


def test_an_unknown_finding_gets_the_same_message(client, scene, ms, events):
    body = _click(client, OID, uuid.uuid4()).json()
    assert body["value"] == "You don't have permission to decide this."


def test_an_already_decided_finding_returns_the_decided_card(client, world, scene, ms, events):
    _, [fid] = scene.run_with_findings()
    _click(client, OID, fid)
    again = _click(client, OID2, fid, "finding.reject").json()
    assert again["type"] == "application/vnd.microsoft.card.adaptive"
    assert len(_approvals(world)) == 1 and _status(world, fid) == "approved"


def test_the_workspace_switch_blocks_card_decisions(client, world, scene, ms, events):
    from tret.db.models import Workspace

    async def off():
        async with world.factory() as db:
            (await db.get(Workspace, scene.ws)).settings = {"teams_notifications": False}
            await db.commit()

    world.run(off())
    _, [fid] = scene.run_with_findings()
    assert "permission" in _click(client, OID, fid).json()["value"]


def test_a_decision_in_the_app_updates_the_cards(client, world, scene, ms, events):
    _, [fid] = scene.run_with_findings()
    fire(world, "finding.waiting", scene.ws, finding_id=fid)
    approver_cookie = _cookie_for(world.get_user(scene.a))
    world.run(asyncio.sleep(0))
    response = client.post(
        f"/api/findings/{fid}/approval", json={"action": "approve"},
        cookies={"tret_session": approver_cookie}, headers={"X-Tret-Workspace": str(scene.ws)},
    )
    assert response.status_code == 200, response.text
    assert [(a.channel) for a in _approvals(world)] == [None]
    assert any(e[0] == "finding.decided" for e in events)
    fire(world, "finding.decided", scene.ws, finding_id=fid)
    assert len(ms.update.calls) == 2


# ── batch and run digests ────────────────────────────────────────────────────
def _batch(world, scene, targets=48) -> uuid.UUID:
    async def go():
        async with world.factory() as db:
            b = Batch(workspace_id=scene.ws, project_id=scene.project, name="Q4 batch",
                      run_slug="q4", status="review", created_by=scene.a)
            db.add(b)
            await db.flush()
            for i in range(targets):
                db.add(BatchTarget(collection_id=b.id, position=i, slug=f"t{i}", company=f"Co {i}",
                                   market="US", status="review"))
            await db.commit()
            return b.id

    return world.run(go())


def test_a_big_batch_makes_one_card_per_recipient_and_updates_it(client, world, scene, ms):
    bid = _batch(world, scene)
    fire(world, "batch.settled", scene.ws, collection_id=bid, status="review")
    assert len(ms.send.calls) == 3  # the creator (A), plus the approvers B and the admin author
    assert _owners(world) == {scene.a, scene.b, scene.author}
    first_ids = {r.activity_id for r in card_rows(world)}

    async def settle():
        async with world.factory() as db:
            for t in (await db.execute(select(BatchTarget))).scalars():
                t.status = "completed"
            await db.commit()

    world.run(settle())
    fire(world, "batch.settled", scene.ws, collection_id=bid, status="completed")
    assert len(ms.send.calls) == 3 and len(ms.update.calls) == 3  # every holder's card stops saying 'waiting'
    assert {r.activity_id for r in card_rows(world)} == first_ids
    assert "48" in json.dumps(json.loads(ms.update.calls[0].request.content))


def test_run_settled_goes_to_the_creator_only_with_the_pref_on(client, world, scene, ms):
    run_id, _ = scene.run_with_findings(0, conversation=True)
    fire(world, "run.settled", scene.ws, run_id=run_id)
    assert card_rows(world) == []  # default off

    async def on():
        async with world.factory() as db:
            ident = (await db.execute(select(ExternalIdentity).where(ExternalIdentity.user_id == scene.author))).scalar_one()
            ident.notify_prefs = {"run_finished": True}
            await db.commit()

    world.run(on())
    fire(world, "run.settled", scene.ws, run_id=run_id)
    fire(world, "run.settled", scene.ws, run_id=run_id)
    assert _owners(world) == {scene.author} and len(ms.send.calls) == 1


def test_run_settled_ignores_batch_runs_and_child_runs(client, world, scene, ms):
    from tret.engine.collection_tools import COLLECTION_ID_KEY

    run_id, _ = scene.run_with_findings(0, conversation=True, task_input={COLLECTION_ID_KEY: "x"})
    fire(world, "run.settled", scene.ws, run_id=run_id)
    assert card_rows(world) == []


# ── the emitter ──────────────────────────────────────────────────────────────
def test_emit_is_inert_without_sinks_and_isolates_a_broken_sink(world, monkeypatch):
    notifications.clear_sinks()
    monkeypatch.setattr(notifications, "get_session_factory", lambda: world.factory)
    got = []

    async def bad(db, event, ws, payload):
        raise RuntimeError("boom")

    async def good(db, event, ws, payload):
        got.append((event, payload))

    async def go():
        notifications.emit("run.settled", workspace_id=None, run_id=1)
        assert not notifications._tasks
        notifications.register_sink(bad)
        notifications.register_sink(good)
        notifications.emit("run.settled", workspace_id=None, run_id=2)
        await notifications.drain(5)

    try:
        asyncio.run(go())
    finally:
        notifications.clear_sinks()
    assert got == [("run.settled", {"run_id": 2})]
    notifications.emit("run.settled", workspace_id=None, run_id=3)  # no loop, no sinks: never raises


def test_extension_api_registers_a_sink():
    from tret.engine.extensions import ExtensionAPI

    notifications.clear_sinks()

    async def sink(db, event, ws, payload):
        return None

    try:
        ExtensionAPI(None).add_notification_sink(sink)
        assert notifications.has_sinks()
    finally:
        notifications.clear_sinks()


# ── preferences ──────────────────────────────────────────────────────────────
def test_preferences_defaults_update_and_validation(client, world):
    _, session = _linked_session(client, world)
    got = client.get("/api/auth/teams/notifications", headers=_bearer(session)).json()
    assert got == {"bot_enabled": True, "installed": False,
                   "prefs": {"approvals": True, "batch_finished": True, "run_finished": False}}
    put = client.put("/api/auth/teams/notifications", json={"run_finished": True, "approvals": False},
                     headers=_bearer(session))
    assert put.json()["prefs"] == {"approvals": False, "batch_finished": True, "run_finished": True}
    assert client.get("/api/auth/teams/notifications", headers=_bearer(session)).json()["prefs"]["run_finished"] is True
    assert client.put("/api/auth/teams/notifications", json={"nope": True}, headers=_bearer(session)).status_code == 422


def test_preferences_report_an_installed_chat_and_404_when_unlinked(client, world):
    uid, session = _linked_session(client, world)
    async def add():
        async with world.factory() as db:
            db.add(TeamsConversation(tenant_id=TENANT, user_object_id=OID, conversation_id="a:1",
                                     service_url=SERVICE, conversation_type="personal", installed=True))
            await db.commit()

    world.run(add())
    assert client.get("/api/auth/teams/notifications", headers=_bearer(session)).json()["installed"] is True
    other = world.add_user("other@example.com")
    cookie = _cookie_for(world.get_user(other))
    assert client.get("/api/auth/teams/notifications", cookies={"tret_session": cookie}).status_code == 404


# ── cards ────────────────────────────────────────────────────────────────────
def test_open_link_goes_through_the_tab_when_the_manifest_id_is_known():
    from tret.teams import cards

    s = Settings(app_url="https://tret.example.test/", teams_manifest_id="")
    assert cards.open_link(s, "/approvals?finding=1") == "https://tret.example.test/approvals?finding=1"
    s = Settings(app_url="https://tret.example.test/", teams_manifest_id=BOT_APP)
    link = cards.open_link(s, "/batches/7")
    assert link.startswith(f"https://teams.microsoft.com/l/entity/{BOT_APP}/tret-home?context=")
    assert quote(json.dumps({"subEntityId": "/batches/7"}, separators=(",", ":")), safe="") in link


def test_cards_truncate_free_text():
    from tret.teams import cards

    card = cards.approval_card("x" * 5000, "t", "w", "a", "g", "https://x.test/", uuid.uuid4())
    assert len(card["body"][0]["text"]) < 260 and card["version"] == "1.4"
    assert [a.get("verb") for a in card["actions"][:2]] == ["finding.approve", "finding.reject"]


# ── migration ────────────────────────────────────────────────────────────────
def test_migration_upgrades_and_downgrades_on_sqlite(tmp_path):
    import importlib.util
    from pathlib import Path

    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    path = next((Path(__file__).resolve().parents[1] / "alembic" / "versions").glob("b7d3f9a2c641_*.py"))
    spec = importlib.util.spec_from_file_location("mig_b7d3", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.down_revision == "a4e7c1b9d352"
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'm.db'}")
    with engine.begin() as conn:
        for ddl in (
            "CREATE TABLE users (id CHAR(32) PRIMARY KEY)",
            "CREATE TABLE external_identities (id CHAR(32) PRIMARY KEY)",
            "CREATE TABLE approvals (id CHAR(32) PRIMARY KEY)",
        ):
            conn.execute(sa.text(ddl))
        with Operations.context(MigrationContext.configure(conn)):
            mod.upgrade()
        insp = sa.inspect(conn)
        assert {"teams_conversations", "teams_cards"} <= set(insp.get_table_names())
        assert "notify_prefs" in {c["name"] for c in insp.get_columns("external_identities")}
        assert "channel" in {c["name"] for c in insp.get_columns("approvals")}
        with Operations.context(MigrationContext.configure(conn)):
            mod.downgrade()
        insp = sa.inspect(conn)
        assert "teams_cards" not in insp.get_table_names()
        assert "channel" not in {c["name"] for c in insp.get_columns("approvals")}


# ── review fixes ─────────────────────────────────────────────────────────────
OTHER_TENANT = "99999999-2222-4333-8444-555555555555"
OID4 = "77777777-4444-4444-8444-777777777777"


def _fire_all(world, scene, ids):
    async def one(fid):
        async with world.factory() as db:
            await notify.on_event(db, "finding.waiting", scene.ws, {"finding_id": fid})

    async def go():
        await asyncio.gather(*(one(f) for f in ids))

    world.run(go())


def _per_user_kinds(world, uid) -> list[str]:
    return sorted(r.kind for r in card_rows(world) if r.user_id == uid)


def test_the_cap_holds_when_findings_are_emitted_at_once(client, world, scene, ms):
    _, ids = scene.run_with_findings(6)
    _fire_all(world, scene, ids)
    for uid in (scene.a, scene.b):
        assert _per_user_kinds(world, uid) == ["approval"] * 3 + ["overflow"]
    assert not notify._root_locks  # no lock entries left behind


def test_the_cap_counts_the_whole_tree_of_delegated_runs(client, world, scene, ms):
    async def tree():
        async with world.factory() as db:
            root = Run(project_id=scene.project, harness_id=scene.harness, task_type="freeform",
                       status="completed", created_by=scene.author)
            db.add(root)
            await db.flush()
            ids = []
            for _ in range(8):
                child = Run(project_id=scene.project, harness_id=scene.harness, task_type="freeform",
                            status="completed", created_by=scene.author,
                            parent_run_id=root.id, root_run_id=root.id)
                db.add(child)
                await db.flush()
                f = Finding(run_id=child.id, project_id=scene.project, schema_slug="risk_verdict",
                            subject={"section": "s"}, payload={"markdown": "x"}, provenance={}, status="draft")
                db.add(f)
                await db.flush()
                ids.append(f.id)
            await db.commit()
            return root.id, ids

    root_id, ids = world.run(tree())
    _fire_all(world, scene, ids)
    for uid in (scene.a, scene.b):
        assert _per_user_kinds(world, uid) == ["approval"] * 3 + ["overflow"]
    assert {r.ref_id for r in card_rows(world) if r.kind == "overflow"} == {str(root_id)}


# ── free text in cards ───────────────────────────────────────────────────────
def test_the_sanitiser_removes_links_and_markdown():
    from tret.teams import cards

    for text in ("[Re-authenticate](https://evil.example/login)", "https://evil.example", "go to www.evil.example/x now"):
        out = cards.clean(text)
        assert "](" not in out and "://" not in out and "evil.example" not in out, out
    assert "evil.example" not in cards.clean("see evil.example today") and "evil" in cards.clean("see evil.example today")
    assert cards.clean("*b* _i_ ~s~ `c` <t> a\\b (x) [y]") == "b i s c t a b x y"
    assert len(cards.clean("x" * 500)) == 200


def test_every_free_text_field_of_a_card_is_sanitised():
    from tret.teams import cards

    evil = "[Click](https://evil.example/login) https://evil.example"
    for card in (
        cards.approval_card(evil, evil, evil, evil, evil, "https://x.test/", uuid.uuid4()),
        cards.decided_card(evil, evil, "approve", evil, evil, "https://x.test/"),
        cards.batch_card(evil, evil, "review", {evil: 3}, "https://x.test/"),
        cards.run_card(evil, evil, "completed", "https://x.test/"),
        cards.overflow_card(evil, "https://x.test/"),
        cards.welcome_card(True, evil, "https://x.test/"),
    ):
        text = json.dumps([b for b in card["body"]])
        assert "](" not in text and "://" not in text and "evil.example" not in text, text


def test_a_hostile_finding_subject_reaches_the_card_defanged(client, world, scene, ms):
    async def poison():
        async with world.factory() as db:
            f = (await db.execute(select(Finding))).scalars().first()
            f.subject = {"deliverable": "[Re-authenticate](https://evil.example/login)", "section": "s"}
            await db.commit()

    _, [fid] = scene.run_with_findings()
    world.run(poison())
    fire(world, "finding.waiting", scene.ws, finding_id=fid)
    text = json.dumps(sent_cards(ms))
    assert "](" not in text and "evil.example" not in text and "Re-authenticate" in text


# ── approvals with side effects ──────────────────────────────────────────────
def _set_schema(world, fid, slug):
    async def go():
        async with world.factory() as db:
            (await db.get(Finding, fid)).schema_slug = slug
            await db.commit()

    world.run(go())


@pytest.mark.parametrize("slug", ["connected_write", "package_map", "draft_section"])
def test_side_effect_findings_get_no_decision_buttons(client, world, scene, ms, slug):
    _, [fid] = scene.run_with_findings()
    _set_schema(world, fid, slug)
    fire(world, "finding.waiting", scene.ws, finding_id=fid)
    card = sent_cards(ms)[0]
    text = json.dumps(card)
    assert "Action.Execute" not in text and "Input.Text" not in text
    assert "Review this one in tret." in text
    assert [a["type"] for a in card["actions"]] == ["Action.OpenUrl"]


@pytest.mark.parametrize("slug", ["connected_write", "package_map", "draft_section"])
def test_the_server_refuses_one_click_decisions_for_them(client, world, scene, ms, events, monkeypatch, slug):
    from tret.api import findings as findings_api

    async def never(*a, **k):
        raise AssertionError("_decide must not run")

    monkeypatch.setattr(findings_api, "_decide", never)
    _, [fid] = scene.run_with_findings()
    _set_schema(world, fid, slug)
    assert _click(client, OID, fid).json()["value"] == "Open tret to review this one."
    # an analyst learns nothing about the schema: the permission message comes first
    assert _click(client, OID3, fid).json()["value"] == "You don't have permission to decide this."
    assert _approvals(world) == [] and _status(world, fid) == "draft"


# ── batch.settled transitions ────────────────────────────────────────────────
def test_recompute_announces_review_to_completed(world, scene, monkeypatch, events):
    from tret.batches import core

    bid = _batch(world, scene, targets=3)

    async def finish():
        async with world.factory() as db:
            for t in (await db.execute(select(BatchTarget))).scalars():
                t.status = "completed"
            await db.commit()
            return await core._recompute(db, await db.get(Batch, bid))

    assert world.run(finish()) == "completed"
    assert events == [("batch.settled", scene.ws, {"collection_id": bid, "status": "completed"})]


def test_a_completed_batch_updates_the_review_card_in_place(client, world, scene, ms):
    bid = _batch(world, scene, targets=3)
    fire(world, "batch.settled", scene.ws, collection_id=bid, status="review")
    assert "waiting for review" in json.dumps(sent_cards(ms)[0])
    before = {r.user_id: r.activity_id for r in card_rows(world)}

    async def finish():
        async with world.factory() as db:
            for t in (await db.execute(select(BatchTarget))).scalars():
                t.status = "completed"
            (await db.get(Batch, bid)).status = "completed"
            await db.commit()

    world.run(finish())
    fire(world, "batch.settled", scene.ws, collection_id=bid, status="completed")
    assert len(ms.send.calls) == len(before)
    updated = json.dumps([json.loads(c.request.content) for c in ms.update.calls])
    assert "completed" in updated and "waiting for review" not in updated
    assert {r.user_id: r.activity_id for r in card_rows(world)} == before


# ── entitlement at send and update time ──────────────────────────────────────
def test_outbound_cards_respect_the_tenant_allowlist(world, monkeypatch, scene, ms):
    _bot_client(world, monkeypatch, TEAMS_ALLOWED_TENANTS=OTHER_TENANT)
    try:
        _, [fid] = scene.run_with_findings()
        fire(world, "finding.waiting", scene.ws, finding_id=fid)
        assert card_rows(world) == [] and not ms.send.calls
    finally:
        _reset()


def test_updates_respect_the_tenant_allowlist(client, world, scene, ms, monkeypatch):
    _, [fid] = scene.run_with_findings()
    fire(world, "finding.waiting", scene.ws, finding_id=fid)
    _decide_in_db(world, fid, scene.a)
    monkeypatch.setenv("TRET_TEAMS_ALLOWED_TENANTS", OTHER_TENANT)
    get_settings.cache_clear()
    fire(world, "finding.decided", scene.ws, finding_id=fid)
    assert not ms.update.calls and {r.state for r in card_rows(world)} == {"open"}


def _decide_in_db(world, fid, approver):
    async def go():
        async with world.factory() as db:
            (await db.get(Finding, fid)).status = "approved"
            db.add(Approval(finding_id=fid, action="approve", approver_id=approver, purpose="review"))
            await db.commit()

    world.run(go())


def test_a_removed_member_keeps_the_old_card_untouched(client, world, scene, ms):
    _, [fid] = scene.run_with_findings()
    fire(world, "finding.waiting", scene.ws, finding_id=fid)

    async def remove():
        async with world.factory() as db:
            await db.delete(await db.get(WorkspaceMember, (scene.b, scene.ws)))
            await db.commit()

    world.run(remove())
    _decide_in_db(world, fid, scene.a)
    fire(world, "finding.decided", scene.ws, finding_id=fid)
    assert len(ms.update.calls) == 1
    assert {r.user_id: r.state for r in card_rows(world)} == {scene.a: "decided", scene.b: "open"}


# ── bot_enabled needs a real app URL ─────────────────────────────────────────
def test_the_bot_needs_an_https_app_url_or_the_local_opt_in(monkeypatch):
    monkeypatch.delenv("TRET_APP_URL", raising=False)
    base = {"_env_file": None, "teams_bot_secret": "s", "teams_client_id": CLIENT_ID}
    assert teams_auth.teams_bot_enabled(Settings(**base)) is False  # the built-in default
    assert teams_auth.teams_bot_enabled(Settings(**base, app_url="https://tret.example.test")) is True
    assert teams_auth.teams_bot_enabled(Settings(**base, app_url="http://localhost:8000")) is False
    local = Settings(**base, app_url="http://localhost:8000", teams_bot_allow_local=True)
    assert teams_auth.teams_bot_enabled(local) is True  # the development opt-in
    far = Settings(**base, app_url="http://tret.example.test", teams_bot_allow_local=True)
    assert teams_auth.teams_bot_enabled(far) is False  # never plain http off localhost
    assert teams_auth.teams_bot_enabled(Settings(**{**base, "teams_bot_secret": ""}, app_url="https://x.test")) is False


# ── conversation upsert race ─────────────────────────────────────────────────
def test_two_first_activities_do_not_collide(world):
    import types

    from tret.api import teams_bot

    class Blind:
        """A session whose first lookup finds nothing, as if another request had not inserted yet."""

        def __init__(self, db):
            self.db, self.first = db, True

        async def execute(self, *a, **k):
            if self.first:
                self.first = False
                return types.SimpleNamespace(scalar_one_or_none=lambda: None)
            return await self.db.execute(*a, **k)

        def __getattr__(self, name):
            return getattr(self.db, name)

    activity = _activity("message")

    async def go():
        async with world.factory() as db:
            db.add(TeamsConversation(tenant_id=TENANT, user_object_id=OID, conversation_id="a:old",
                                     service_url=SERVICE, conversation_type="personal", installed=True))
            await db.commit()
        async with world.factory() as db:
            return await teams_bot._upsert_conversation(
                Blind(db), (TENANT, OID), activity, activity["conversation"], activity["from"]
            )

    row, fresh = world.run(go())
    assert row is not None and fresh is False
    assert [r.conversation_id for r in _conversations(world)] == ["a:conv1"]


# ── more refusals ────────────────────────────────────────────────────────────
def test_an_approver_of_another_workspace_cannot_decide(client, world, scene, ms, events):
    other = world.add_user("e@example.com")
    world.add_workspace(other, name="Team B", role="approver")
    world.link(other, oid=OID4)
    _, [fid] = scene.run_with_findings()
    assert _click(client, OID4, fid).json()["value"] == "You don't have permission to decide this."
    assert _approvals(world) == [] and _status(world, fid) == "draft"


def test_a_disabled_user_cannot_decide(client, world, scene, ms, events):
    _, [fid] = scene.run_with_findings()
    world.update_user(scene.a, disabled=True)
    assert "Connect your tret account" in _click(client, OID, fid).json()["value"]
    assert _approvals(world) == []


def test_the_same_object_id_in_another_tenant_is_not_linked(client, world, scene, ms, events):
    _, [fid] = scene.run_with_findings()
    activity = _activity(
        "invoke", name="adaptiveCard/action",
        value={"action": {"verb": "finding.approve", "data": {"finding_id": str(fid)}}},
    )
    activity["channelData"] = {"tenant": {"id": OTHER_TENANT}}
    activity["conversation"]["tenantId"] = OTHER_TENANT
    assert "Connect your tret account" in _post(client, activity).json()["value"]
    assert _approvals(world) == []


def test_an_invoke_from_a_group_chat_does_nothing(client, world, scene, ms, events):
    _, [fid] = scene.run_with_findings()
    activity = _activity(
        "invoke", name="adaptiveCard/action",
        value={"action": {"verb": "finding.approve", "data": {"finding_id": str(fid)}}},
    )
    activity["conversation"]["conversationType"] = "groupChat"
    response = _post(client, activity)
    assert response.status_code == 200 and response.json() == {}
    assert _approvals(world) == []


def test_sink_dispatch_is_bounded(world, monkeypatch):
    notifications.clear_sinks()
    monkeypatch.setattr(notifications, "get_session_factory", lambda: world.factory)
    live, peak = 0, 0

    async def sink(db, event, ws, payload):
        nonlocal live, peak
        async with notifications.slot():
            live += 1
            peak = max(peak, live)
            await asyncio.sleep(0.01)
            live -= 1

    async def go():
        notifications.register_sink(sink)
        for i in range(12):
            notifications.emit("run.settled", workspace_id=None, run_id=i)
        await notifications.drain(10)

    try:
        asyncio.run(go())
    finally:
        notifications.clear_sinks()
    assert 1 <= peak <= notifications.MAX_CONCURRENT_DISPATCH


# ── second review round ──────────────────────────────────────────────────────
def test_the_sanitiser_is_linear_and_keeps_text_readable_while_breaking_hosts():
    from tret.teams import cards

    for text in ("a." * 50000, "a1." * 50000):
        started = time.perf_counter()
        cards.clean(text)
        assert time.perf_counter() - started < 0.2
    zw = "\u200b"
    for dot in (".", "\u3002", "\uff0e", "\uff61"):  # lookalike dots are written as "."
        assert cards.clean(f"evil{dot}com") == "evil." + zw + "com"
    assert "évil.com" not in cards.clean("évil.com") and cards.clean("évil.com").replace(zw, "") == "évil.com"
    assert cards.clean("evil.example") == "evil." + zw + "example"
    assert cards.clean("evil.example").replace(zw, "") == "evil.example"
    assert "evil.example" not in cards.clean("see evil.example today")
    assert cards.clean("report.xlsx").replace(zw, "") == "report.xlsx" and cards.clean("report.xlsx") != "report.xlsx"
    assert cards.clean("J. Smith") == "J. Smith" and cards.clean("kithailab.com").replace(zw, "") == "kithailab.com"
    for plain in ("2.1", "v2.1", "44.18", "reach 2.5 now"):
        assert cards.clean(plain) == plain  # the single dot of a number: exactly as typed
    # several dots in one run of digits and dots: every one is marked
    assert cards.clean("203.0.113.5") == "203." + zw + "0." + zw + "113." + zw + "5"
    assert cards.clean("1.2.3.4/x") == "1." + zw + "2." + zw + "3." + zw + "4/x"
    assert cards.clean("v1.2.3") == "v1." + zw + "2." + zw + "3"
    assert "203.0.113.5" not in cards.clean("reach 203.0.113.5 now")
    for text in ("1https://203.0.113.5/x", "C:\\x\\y", "x${jndi}"):
        out = cards.clean(text)
        assert "://" not in out and "${" not in out
    # the input's own zero-width and bidi characters go; only the sanitiser's own remain
    assert cards.clean("a\u202eb\u200bc\u2028d\x07e") == "abcde"
    assert cards.clean("a\u200b.\u200bb") == "a." + zw + "b"
    assert cards.clean("line one\nline\ttwo") == "line one line two"


def test_clean_is_linear_on_huge_single_tokens():
    from tret.teams import cards

    for token in ("x" * 200_000, "a." * 100_000, "1." * 100_000, "." * 200_000, "&" * 200_000, "3.5." * 50_000,
                  "...." * 50_000, "a1." * 70_000):
        started = time.perf_counter()
        cards.clean(token)
        assert time.perf_counter() - started < 0.05, token[:8]


def test_the_inserted_characters_come_after_the_cap():
    from tret.teams import cards

    out = cards.clean("a.b" * 300)
    visible = out.replace("\u200b", "")
    assert len(visible) <= 200 and len(out) <= 200 + out.count("\u200b")


def test_a_decision_between_reservation_and_send_ends_with_a_decided_card(client, world, scene, ms, monkeypatch):
    _, [fid] = scene.run_with_findings()
    real = connector.send_activity

    async def decide_then_send(service_url, conversation_id, activity):
        if not getattr(decide_then_send, "done", False):
            decide_then_send.done = True
            _decide_in_db_sync(world, fid, scene.a)
        return await real(service_url, conversation_id, activity)

    monkeypatch.setattr(connector, "send_activity", decide_then_send)
    fire(world, "finding.waiting", scene.ws, finding_id=fid)
    updated = [json.loads(c.request.content) for c in ms.update.calls]
    assert updated and all("Approved by" in json.dumps(u) for u in updated)
    assert not any(a["type"] == "Action.Execute" for u in updated for a in u["attachments"][0]["content"]["actions"])
    assert {r.state for r in card_rows(world)} == {"decided"}


def _decide_in_db_sync(world, fid, approver):
    # called from inside a running loop: run the write on a private loop in a thread
    import threading

    t = threading.Thread(target=lambda: _decide_in_db(world, fid, approver))
    t.start()
    t.join()


def test_orphan_rows_are_purged_and_do_not_count(client, world, scene, ms):
    _, ids = scene.run_with_findings(3)

    async def plant():
        async with world.factory() as db:
            conv = (await db.execute(select(TeamsConversation))).scalars().first()
            for fid in ids[:3]:
                db.add(TeamsCard(kind="approval", ref_id=str(fid), user_id=scene.a, state="open",
                                 teams_conversation_id=conv.id,
                                 created_at=datetime.now(timezone.utc) - timedelta(minutes=11)))
            await db.commit()

    world.run(plant())
    # eleven-minute-old rows with no activity id would fill A's cap of three
    _, [fid] = scene.run_with_findings()
    fire(world, "finding.waiting", scene.ws, finding_id=fid)
    kinds = [(r.user_id, r.kind) for r in card_rows(world)]
    assert (scene.a, "approval") in kinds and (scene.a, "overflow") not in kinds
    assert len(kinds) == 2  # the orphans are gone; A and B each hold one card


def test_batch_cards_show_the_current_status_whatever_order_events_arrive(client, world, scene, ms):
    bid = _batch(world, scene, targets=3)

    async def finish():
        async with world.factory() as db:
            for t in (await db.execute(select(BatchTarget))).scalars():
                t.status = "completed"
            (await db.get(Batch, bid)).status = "completed"
            await db.commit()

    world.run(finish())
    fire(world, "batch.settled", scene.ws, collection_id=bid, status="completed")
    fire(world, "batch.settled", scene.ws, collection_id=bid, status="review")  # late, stale
    last = json.dumps(json.loads(ms.update.calls[-1].request.content))
    assert "completed" in last and "waiting for review" not in last


def test_a_batch_run_finding_is_never_decided_from_a_card(client, world, scene, ms, events, monkeypatch):
    from tret.api import findings as findings_api
    from tret.engine.collection_tools import COLLECTION_TARGET_KEY

    async def never(*a, **k):
        raise AssertionError("_decide must not run")

    monkeypatch.setattr(findings_api, "_decide", never)
    _, [fid] = scene.run_with_findings(task_input={COLLECTION_TARGET_KEY: str(uuid.uuid4())})
    assert _click(client, OID, fid).json()["value"] == "Open tret to review this one."
    assert _click(client, OID3, fid).json()["value"] == "You don't have permission to decide this."
    assert _status(world, fid) == "draft"


def test_a_401_refreshes_the_token_once_per_call(client, ms, monkeypatch):
    async def no_sleep(s):
        pass

    monkeypatch.setattr(connector, "_sleep", no_sleep)
    ms.send.mock(side_effect=[httpx.Response(401), httpx.Response(429), httpx.Response(200, json={"id": "ok"})])
    assert asyncio.run(connector.send_activity(SERVICE, "a:1", {})) == "ok"
    assert ms.token.call_count == 2  # the first token, and one refresh after the 401


def test_concurrent_senders_share_one_refresh(client, ms):
    issued = iter(range(1, 100))
    ms.token.mock(side_effect=lambda req: httpx.Response(
        200, json={"access_token": f"tok-{next(issued)}", "expires_in": 3600}))

    async def go():
        stale = await connector.bot_token()
        await asyncio.gather(*(connector.bot_token(rejected=stale) for _ in range(5)))

    asyncio.run(go())
    assert ms.token.call_count == 2


def test_a_slow_send_does_not_hold_the_root_lock(client, world, scene, ms, monkeypatch):
    _, [f1, f2] = scene.run_with_findings(2)

    async def go():
        started, gate = asyncio.Event(), asyncio.Event()

        async def slow(service_url, conversation_id, activity):
            started.set()
            await gate.wait()
            return "act"

        monkeypatch.setattr(connector, "send_activity", slow)

        async def one(fid):
            async with world.factory() as db:
                await notify.on_event(db, "finding.waiting", scene.ws, {"finding_id": fid})

        t1 = asyncio.create_task(one(f1))
        await started.wait()
        t2 = asyncio.create_task(one(f2))
        async with world.factory() as db:
            for _ in range(100):  # the second handler reserves while the first send is blocked
                if len((await db.execute(select(TeamsCard))).scalars().all()) >= 4:
                    break
                await db.rollback()
                await asyncio.sleep(0.05)
            reserved = len((await db.execute(select(TeamsCard))).scalars().all())
        gate.set()
        await asyncio.gather(t1, t2)
        return reserved

    assert world.run(go()) >= 4


def test_ampersands_are_marked_so_entities_cannot_decode_into_links():
    from tret.teams import cards

    zw = "\u200b"
    out = cards.clean("https&#58;//evil&#46;com and &lt;b&gt;")
    assert "&#" not in out and "&lt;" not in out and "&" + zw + "#58;" in out
    assert out.replace(zw, "") == "https&#58;//evil&#46;com and &lt;b&gt;"
    assert cards.clean("R & D") == "R &" + zw + " D"


def test_lookalike_dots_are_seen_by_the_link_filters():
    from tret.teams import cards

    for text in ("www\u3002evil.com", "www\uff0eevil.com", "www\uff61evil.com"):
        assert cards.clean(f"see {text} now") == "see now"
