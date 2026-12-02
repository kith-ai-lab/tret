# ruff: noqa: F811  (fixtures imported from test_teams_bot are used as arguments)
"""The conversational Teams bot (tret/teams/chat.py, the chat dispatch in
tret/api/teams_bot.py, the shared chat/document/run functions).

Reuses the Phase 2 helpers. The engine never runs: `_execute_and_record` is
stubbed, and the run stays queued unless a test finishes it. The reply bridge is
tested directly against a fresh event bus with a recording stand-in for the
connector, so the exact outbound requests can be asserted.
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid

import httpx
import pytest
from sqlalchemy import select

from tests.test_teams_bot import (  # noqa: F401  (fixtures are used by name)
    OID,
    OID3,
    SERVICE,
    TENANT,
    Scene,
    _activity,
    _bot_client,
    _conversations,
    _post,
    _reset,
    ms,
    scene,
    world,
)
from tret.api import chat as chat_api
from tret.api import runs as runs_api
from tret.config import get_settings
from tret.db.models import (
    Conversation,
    Document,
    Harness,
    Project,
    Run,
    TeamsConversation,
    Workspace,
    WorkspaceMember,
)
from tret.engine.events import RunEvent, RunEventBus
from tret.net import guard
from tret.services import notifications
from tret.teams import chat, connector, notify

FILE_HOST = "contoso.sharepoint.com"
FILE_URL = f"https://{FILE_HOST}/personal/x/download.aspx?tempauth=SECRET-TOKEN"


# ── fixtures ─────────────────────────────────────────────────────────────────
@pytest.fixture
def chat_scene(world, scene):
    async def go():
        async with world.factory() as db:
            db.add(Harness(workspace_id=scene.ws, name="Chat Assistant", task_profile="chat"))
            await db.commit()

    world.run(go())
    return scene


@pytest.fixture
def engine_stub(monkeypatch):
    async def nothing(run_id, conversation_id):
        return None

    monkeypatch.setattr(chat_api, "_execute_and_record", nothing)


@pytest.fixture
def bridges(monkeypatch):
    started: list[tuple] = []
    monkeypatch.setattr(chat, "start_bridge", lambda run_id, row_id, notice=None: started.append((run_id, row_id)))
    return started


@pytest.fixture
def client(world, monkeypatch, ms, tmp_path, engine_stub, chat_scene):
    c = _bot_client(world, monkeypatch, TEAMS_BOT_CHAT="true", STORAGE_DIR=str(tmp_path / "docs"))
    c.world, c.pending = world, []
    # The webhook returns at once and the work runs in a background task. The test
    # client's loop ends with the request, so the work is collected and run by hand.
    monkeypatch.setattr(chat, "spawn_work", lambda coro: c.pending.append(coro))
    monkeypatch.setattr(chat, "get_session_factory", lambda: world.factory)

    async def public(host):  # name resolution: the download host is a public address
        return ("93.184.216.34",)

    monkeypatch.setattr(guard, "_resolve", public)
    yield c
    _reset()
    notifications.clear_sinks()
    connector.reset_state()


def _run_pending(client):
    queue = getattr(client, "pending", [])
    pending, queue[:] = list(queue), []
    if not pending:
        return

    async def go():
        for coro in pending:
            await coro

    client.world.run(go())


def _msg(client, text="hello", *, oid=OID, msg_id=None, drain=True, **extra):
    response = _post(client, _activity("message", oid=oid, text=text, id=msg_id or f"m-{uuid.uuid4().hex[:8]}", **extra))
    if drain:
        _run_pending(client)
    return response


def _rows(world, model):
    async def go():
        async with world.factory() as db:
            return list((await db.execute(select(model))).scalars().all())

    return world.run(go())


def _row(world, oid=OID) -> TeamsConversation:
    return next(r for r in _conversations(world) if r.user_object_id == oid)


def _finish_runs(world):
    async def go():
        async with world.factory() as db:
            for run in (await db.execute(select(Run))).scalars():
                run.status = "completed"
            await db.commit()

    world.run(go())
    chat._live.clear()  # the bridges (stubbed here) are over


def _sent_text(ms) -> str:
    # The sanitiser's invisible U+200B (after dots inside words) is taken out for readability.
    return json.dumps([json.loads(c.request.content) for c in ms.send.calls]).replace("\\u200b", "")


# ── message handling ─────────────────────────────────────────────────────────
def test_chat_off_keeps_the_notice(world, monkeypatch, ms, scene, engine_stub):
    c = _bot_client(world, monkeypatch)  # TRET_TEAMS_BOT_CHAT unset
    try:
        assert _msg(c).status_code == 200
        assert "This chat sends you tret notifications" in _sent_text(ms)
        assert _rows(world, Conversation) == [] and _rows(world, Run) == []
    finally:
        _reset()


def test_an_unlinked_person_gets_only_the_link_card(client, world, ms, bridges):
    assert _msg(client, "my secret question", oid="66666666-6666-4666-8666-666666666666").status_code == 200
    sent = _sent_text(ms)
    assert "connect your account" in sent and "my secret question" not in sent
    assert len(ms.send.calls) == 1
    assert _rows(world, Conversation) == [] and _rows(world, Run) == [] and bridges == []


def test_a_linked_message_creates_a_session_and_starts_the_turn(client, world, scene, bridges):
    assert _msg(client, "<at>tret</at> What is our flood exposure? ", msg_id="m-1").status_code == 200
    [session] = _rows(world, Conversation)
    [run] = _rows(world, Run)
    assert session.created_by == scene.a and run.conversation_id == session.id
    assert run.task_type == "chat" and run.created_by == scene.a
    assert run.task_input["message"] == "What is our flood exposure?"
    row = _row(world)
    assert (row.workspace_id, row.chat_conversation_id) == (scene.ws, session.id)
    assert row.active_run_id == str(run.id) and row.reply_to_id == "m-1"
    assert bridges == [(run.id, row.id)]


def test_the_next_message_reuses_the_session_and_new_starts_another(client, world, scene, bridges):
    _msg(client, "one")
    _finish_runs(world)
    _msg(client, "two")
    assert len(_rows(world, Conversation)) == 1 and len(_rows(world, Run)) == 2
    _finish_runs(world)
    _msg(client, "NEW")
    assert _row(world).chat_conversation_id is None
    _msg(client, "three")
    assert len(_rows(world, Conversation)) == 2


def test_help_is_a_card_with_one_fact_per_command(client, ms, bridges):
    _msg(client, "Help")
    card = json.loads(ms.send.calls[0].request.content)["attachments"][0]["content"]
    intro, facts = card["body"]
    assert intro["text"] == "Send a message to talk to your agent. To use a command, send the word on its own."
    assert facts["type"] == "FactSet"
    assert [f["title"] for f in facts["facts"]] == ["help", "new", "workspace", "stop"]
    assert all(f["value"] and "\n" not in f["value"] for f in facts["facts"]) and bridges == []


def test_the_welcome_names_the_tret_account_and_says_what_is_on(client, world, ms, bridges):
    _post(client, _activity("installationUpdate", action="add", oid="77777777-1111-4111-8111-777777777777"))
    assert "connect your account" in _sent_text(ms)  # not linked: only the link card
    ms.send.calls.reset()
    uid = world.add_user("pat@example.com")
    world.link(uid, oid="88888888-1111-4111-8111-888888888888")
    _post(client, _activity("installationUpdate", action="add", oid="88888888-1111-4111-8111-888888888888"))
    assert "Connected to tret as Alice. Send a message here to talk to your agent, or type help." in _sent_text(ms)


def test_clean_identity_keeps_dots_and_nothing_dangerous():
    from tret.teams import cards

    assert cards.clean_identity("pat.lee@example.com") == "pat.lee@example.com"
    assert cards.clean_identity("first_last@example.com") == "first_last@example.com"
    assert cards.clean_identity("Pat [click](https://evil.example) _x_ *b*") == "Pat click x b"
    assert "://" not in cards.clean_identity("see https://evil.example/x") and "evil" not in cards.clean_identity("see https://evil.example/x")
    assert cards.clean_identity("a\u202eb\u200bc\nd") == "abc d"
    assert len(cards.clean_identity("n" * 500)) == 100
    assert cards.clean_identity(None) == ""


def test_a_very_long_message_is_refused(client, world, ms, bridges):
    _msg(client, "x" * 32_001)
    assert "That message is too long" in _sent_text(ms)
    assert _rows(world, Run) == [] and bridges == []


def test_group_chats_are_not_served(client, world, ms, bridges):
    activity = _activity("message", text="hi", id="m-1")
    activity["conversation"]["conversationType"] = "groupChat"
    assert _post(client, activity).json() == {}
    assert _rows(world, Run) == [] and not ms.send.calls


def test_a_busy_session_offers_to_stop(client, world, ms, bridges):
    _msg(client, "one")
    ms.send.calls.reset()
    _msg(client, "two")  # the first run is still queued
    [run] = _rows(world, Run)
    sent = json.loads(ms.send.calls[0].request.content)["attachments"][0]["content"]
    assert "Still working on the last message." in json.dumps(sent)
    assert sent["actions"][0]["verb"] == "chat.stop" and sent["actions"][0]["data"] == {"run_id": str(run.id)}


def test_a_draining_process_says_so(client, world, ms, bridges):
    client.app.state.draining = True
    _msg(client, "hello")
    assert "tret is restarting. Try again in a minute." in _sent_text(ms)
    assert _rows(world, Run) == []


def test_an_engine_error_is_not_echoed(client, world, ms, bridges, monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("SECRET INTERNALS")

    monkeypatch.setattr(chat_api, "start_chat_turn", boom)
    _msg(client, "hello")
    assert "SECRET INTERNALS" not in _sent_text(ms) and "Something went wrong" in _sent_text(ms)


# ── workspaces ───────────────────────────────────────────────────────────────
def _second_workspace(world, scene, name="Team B", role="analyst") -> uuid.UUID:
    ws = world.add_workspace(scene.a, name=name, role=role)

    async def go():
        async with world.factory() as db:
            db.add(Project(workspace_id=ws, name="P"))
            db.add(Harness(workspace_id=ws, name="Chat Assistant", task_profile="chat"))
            await db.commit()

    world.run(go())
    return ws


def _click(client, verb, data, oid=OID):
    activity = _activity(
        "invoke", oid=oid, name="adaptiveCard/action",
        value={"action": {"type": "Action.Execute", "verb": verb, "data": data}},
    )
    return _post(client, activity).json()


def test_a_person_in_two_workspaces_gets_the_picker(client, world, scene, ms, bridges):
    other = _second_workspace(world, scene)
    _msg(client, "hello")
    card = json.loads(ms.send.calls[0].request.content)["attachments"][0]["content"]
    choice = next(b for b in card["body"] if b["type"] == "Input.ChoiceSet")
    assert {c["value"] for c in choice["choices"]} == {str(scene.ws), str(other)}
    assert card["actions"][0]["verb"] == "chat.workspace"
    assert _rows(world, Run) == [] and bridges == []  # the message is not queued


def test_choosing_a_workspace_is_checked_and_stored(client, world, scene, ms, bridges):
    other = _second_workspace(world, scene)
    foreign = world.add_workspace(world.add_user("z@example.com"), name="Not mine", role="owner")
    refused = _click(client, "chat.workspace", {"workspace_id": str(foreign)})
    assert "access" in refused["value"] and _row(world).workspace_id is None
    ok = _click(client, "chat.workspace", {"workspace_id": str(other)})
    assert "Workspace set to Team B." in json.dumps(ok["value"])
    row = _row(world)
    assert row.workspace_id == other and row.chat_conversation_id is None
    _msg(client, "hello")
    [session] = _rows(world, Conversation)
    assert session.created_by == scene.a


def test_a_removed_membership_falls_back(client, world, scene, bridges):
    other = _second_workspace(world, scene)
    _click(client, "chat.workspace", {"workspace_id": str(other)})

    async def leave():
        async with world.factory() as db:
            await db.delete(await db.get(WorkspaceMember, (scene.a, other)))
            await db.commit()

    world.run(leave())
    _msg(client, "hello")  # one membership left: that one
    assert _row(world).workspace_id == scene.ws and len(_rows(world, Run)) == 1


def test_the_workspace_switch_blocks_chat(client, world, scene, ms, bridges):
    async def off():
        async with world.factory() as db:
            (await db.get(Workspace, scene.ws)).settings = {"teams_notifications": False}
            await db.commit()

    world.run(off())
    _msg(client, "hello")
    assert "not available" in _sent_text(ms) and _rows(world, Run) == []


# ── stopping ─────────────────────────────────────────────────────────────────
class _FakeEngine:
    def __init__(self):
        self.cancelled: list = []

    def cancel(self, run_id):
        self.cancelled.append(run_id)
        return True


def test_stop_cancels_the_active_run(client, world, ms, bridges, monkeypatch):
    engine = _FakeEngine()
    monkeypatch.setattr(runs_api, "get_harness_engine", lambda: engine)
    _msg(client, "stop")
    assert "Nothing is running." in _sent_text(ms)
    _msg(client, "hello")
    [run] = _rows(world, Run)
    _msg(client, "STOP")
    assert engine.cancelled == [run.id] and "Stopped." in _sent_text(ms)


def test_the_stop_button_only_stops_this_chats_active_run(client, world, ms, bridges, monkeypatch):
    engine = _FakeEngine()
    monkeypatch.setattr(runs_api, "get_harness_engine", lambda: engine)
    _msg(client, "hello")
    [run] = _rows(world, Run)
    refused = _click(client, "chat.stop", {"run_id": str(uuid.uuid4())})
    assert "not running" in refused["value"] and engine.cancelled == []
    other_person = _click(client, "chat.stop", {"run_id": str(run.id)}, oid=OID3)
    assert engine.cancelled == [] and "Connect" in json.dumps(other_person) or "not running" in json.dumps(other_person)
    ok = _click(client, "chat.stop", {"run_id": str(run.id)})
    assert engine.cancelled == [run.id] and "Stopped." in json.dumps(ok["value"])


# ── files in ─────────────────────────────────────────────────────────────────
def _file(name="notes.txt", url=FILE_URL):
    return {"contentType": chat.FILE_CONTENT_TYPE, "name": name, "content": {"downloadUrl": url, "fileType": "txt"}}


def test_an_allowed_file_becomes_a_document_on_the_turn(client, world, ms, bridges, caplog):
    route = ms.get(url__regex=rf"https://{FILE_HOST}/.*").mock(return_value=httpx.Response(200, content=b"flood notes\n"))
    caplog.set_level(logging.DEBUG)
    _msg(client, "", attachments=[_file()])
    [doc] = _rows(world, Document)
    [run] = _rows(world, Run)
    assert doc.filename == "notes.txt" and run.document_ids == [doc.id]
    assert run.task_input["message"] == "See the attached files."
    request = route.calls[0].request
    assert "authorization" not in {k.lower() for k in request.headers} and request.url.host == FILE_HOST
    assert "SECRET-TOKEN" not in caplog.text and "tempauth" not in caplog.text


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example/notes.txt",
        "http://contoso.sharepoint.com/notes.txt",
        "https://user:pw@contoso.sharepoint.com/notes.txt",
        "https://contoso.sharepoint.com:8443/notes.txt",
        "https://sharepoint.com.evil.example/notes.txt",
    ],
)
def test_a_bad_download_address_is_refused_without_a_run(client, world, ms, bridges, url):
    route = ms.get(url__regex=r".*").mock(return_value=httpx.Response(200, content=b"x"))
    _msg(client, "read this", attachments=[_file(url=url)])
    assert not route.calls and "I could not read notes.txt" in _sent_text(ms)
    assert _rows(world, Run) == [] and bridges == []


def test_an_oversize_file_is_refused_and_leaves_nothing(client, world, ms, bridges, monkeypatch, tmp_path):
    monkeypatch.setattr(chat, "MAX_DOCUMENT_BYTES", 100)
    ms.get(url__regex=rf"https://{FILE_HOST}/.*").mock(return_value=httpx.Response(200, content=b"x" * 500))
    _msg(client, "read this", attachments=[_file()])
    assert "size limit" in _sent_text(ms) and _rows(world, Run) == [] and _rows(world, Document) == []
    assert not list((tmp_path / "docs").glob(".incoming-teams-*"))


def test_six_files_are_refused(client, world, ms, bridges):
    route = ms.get(url__regex=r".*").mock(return_value=httpx.Response(200, content=b"x"))
    _msg(client, "read these", attachments=[_file(f"f{i}.txt") for i in range(6)])
    assert not route.calls and "at most 5" in _sent_text(ms) and _rows(world, Run) == []


def test_pasted_images_alone_get_a_note(client, world, ms, bridges):
    _msg(client, "", attachments=[{"contentType": "image/png", "contentUrl": "https://x.test/a.png"}])
    assert "not pasted images yet" in _sent_text(ms) and _rows(world, Run) == []


# ── the bridge ───────────────────────────────────────────────────────────────
class _Wire:
    """Stands in for the connector: records every outbound activity."""

    def __init__(self, fail_streaming=False, fail_all_streaming_after_start=False):
        self.calls: list[dict] = []
        self.fail_streaming = fail_streaming
        self.fail_after_start = fail_all_streaming_after_start

    async def send_activity(self, service_url, conversation_id, activity, **kwargs):
        streaming = "max_attempts" in kwargs
        self.calls.append({"activity": activity, "streaming": streaming, "kwargs": kwargs})
        if streaming and (self.fail_streaming or (self.fail_after_start and len(self.calls) > 1)):
            raise connector.ConnectorError(403, "http_403")
        return f"act-{len(self.calls)}"

    @property
    def activities(self) -> list[dict]:
        return [c["activity"] for c in self.calls]


@pytest.fixture
def bridge_env(world, scene, monkeypatch):
    """A row with an active run, a fresh bus, a recording wire and a fake clock."""
    run_id = uuid.uuid4()

    async def make():
        async with world.factory() as db:
            conv = Conversation(project_id=scene.project, harness_id=scene.harness, created_by=scene.a)
            db.add(conv)
            db.add(Run(id=run_id, project_id=scene.project, harness_id=scene.harness, task_type="chat",
                       status="queued", created_by=scene.a))
            await db.flush()
            row = (
                await db.execute(select(TeamsConversation).where(TeamsConversation.user_object_id == OID))
            ).scalar_one()
            row.conversation_id, row.active_run_id, row.reply_to_id = "a:bridge", str(run_id), "m-9"
            row.chat_conversation_id, row.workspace_id = conv.id, scene.ws
            await db.commit()
            return row.id, conv.id

    row_id, session_id = world.run(make())
    bus = RunEventBus()
    wire = _Wire()
    clock = {"t": 1000.0}
    monkeypatch.setattr(chat, "get_session_factory", lambda: world.factory)
    monkeypatch.setattr(chat, "get_event_bus", lambda: bus)
    monkeypatch.setattr(connector, "send_activity", wire.send_activity)
    monkeypatch.setattr(chat, "_clock", lambda: clock["t"])
    monkeypatch.setattr(get_settings(), "app_url", "https://tret.example.test")

    def active_run() -> str | None:
        async def go():
            async with world.factory() as db:
                return (await db.get(TeamsConversation, row_id)).active_run_id

        return world.run(go())

    return type("Env", (), dict(run_id=run_id, row_id=row_id, session_id=session_id, bus=bus, wire=wire,
                                clock=clock, active_run=staticmethod(active_run)))


async def _drive(env, script, *, monkeypatch=None):
    """Run the bridge while `script(publish, settle)` feeds it events."""
    task = asyncio.create_task(chat.relay_run(env.run_id, env.row_id))

    async def publish(type_, **data):
        await env.bus.publish(env.run_id, RunEvent(type_, data))
        await asyncio.sleep(0.08)

    for _ in range(25):  # the bridge looks up its target and sends the opening request
        await asyncio.sleep(0.02)
        if env.wire.calls:
            break
    await asyncio.sleep(0.05)
    await script(publish)
    await asyncio.wait_for(task, 10)


def test_the_stream_sequence_is_exact(world, bridge_env):
    env = bridge_env

    async def script(publish):
        await publish("tool_call", tool="secret_tool", id="t1", arguments={"q": "classified"})  # too soon: skipped
        env.clock["t"] += 2
        await publish("tool_call", tool="secret_tool", id="t2", arguments={"q": "classified"})
        env.clock["t"] += 1
        await publish("text_delta", text="Hel")
        env.clock["t"] += 0.3
        await publish("text_delta", text="lo")  # within the second: not sent
        env.clock["t"] += 1
        await publish("text_delta", text=" world")
        env.clock["t"] += 0.1
        await publish("done")

    world.run(_drive(env, script))
    a = env.wire.activities
    assert [x["type"] for x in a] == ["typing", "typing", "typing", "typing", "message"]
    start, info, first, second, final = a
    assert start["text"] == "Working…" and start["replyToId"] == "m-9"
    assert start["entities"] == [{"type": "streaminfo", "streamType": "informative", "streamSequence": 1}]
    assert info["text"] == "Working: using a tool…"
    assert info["entities"][0] == {"type": "streaminfo", "streamId": "act-1", "streamType": "informative", "streamSequence": 2}
    assert (first["text"], first["entities"][0]["streamSequence"], first["entities"][0]["streamType"]) == ("Hel", 3, "streaming")
    assert (second["text"], second["entities"][0]["streamSequence"]) == ("Hello world", 4)
    assert final["text"] == "Hello world"
    assert final["entities"] == [{"type": "streaminfo", "streamId": "act-1", "streamType": "final"}]
    card = final["attachments"][0]["content"]
    assert [x["type"] for x in card["actions"]] == ["Action.OpenUrl"]
    assert card["actions"][0]["url"] == f"https://tret.example.test/?session={env.session_id}"
    assert "secret_tool" not in json.dumps(a) and "classified" not in json.dumps(a)
    assert all(c["kwargs"].get("max_attempts") == 2 for c in env.wire.calls[:-1])
    assert env.active_run() is None


def test_an_error_ends_with_a_cleaned_reason(world, bridge_env):
    env = bridge_env

    async def script(publish):
        await publish("error", message="Failed at /srv/tret/secret.py: key sk-123", status="failed")

    world.run(_drive(env, script))
    final = env.wire.activities[-1]
    assert final["type"] == "message" and final["text"] == "The run failed. Open tret for details."
    assert "secret" not in json.dumps(env.wire.activities) and "sk-123" not in json.dumps(env.wire.activities)
    assert env.active_run() is None


def test_a_cancelled_run_says_stopped(world, bridge_env):
    async def script(publish):
        await publish("error", message="cancelled by the user", status="cancelled")

    world.run(_drive(bridge_env, script))
    assert bridge_env.wire.activities[-1]["text"] == "Stopped."


def test_a_refused_stream_falls_back_to_one_plain_message(world, bridge_env):
    env = bridge_env
    env.wire.fail_streaming = True

    async def script(publish):
        env.clock["t"] += 5
        await publish("text_delta", text="The answer.")
        await publish("done")

    world.run(_drive(env, script))
    plain = [c for c in env.wire.calls if not c["streaming"]]
    assert len(plain) == 1 and plain[0]["activity"]["text"] == "The answer."
    assert plain[0]["activity"]["attachments"] and "entities" not in plain[0]["activity"]
    assert env.active_run() is None


def test_a_stream_that_fails_midway_is_closed_if_possible_and_the_answer_still_arrives(world, bridge_env):
    env = bridge_env
    env.wire.fail_after_start = True

    async def script(publish):
        env.clock["t"] += 5
        await publish("text_delta", text="Partial")
        await publish("done")

    world.run(_drive(env, script))
    assert [c["activity"]["type"] for c in env.wire.calls] == ["typing", "typing", "message", "message"]
    assert env.wire.calls[-1]["streaming"] is False and env.wire.calls[-1]["activity"]["text"] == "Partial"


def test_the_stream_is_closed_at_eight_minutes_and_the_answer_follows_as_a_new_message(world, bridge_env):
    env = bridge_env

    async def script(publish):
        env.clock["t"] += 2
        await publish("text_delta", text="First part.")
        env.clock["t"] += chat.STREAM_CUTOVER_SECONDS
        await publish("text_delta", text=" Second part.")
        await publish("done")

    world.run(_drive(env, script))
    a = env.wire.activities
    closed = next(x for x in a if x["type"] == "message" and x.get("entities"))
    assert closed["text"] == "First part." + chat.CUTOVER_NOTE
    assert closed["entities"][0]["streamType"] == "final"
    last = a[-1]
    assert last["type"] == "message" and not last.get("entities") and last["text"] == "First part. Second part."
    assert sum(1 for x in a if x["type"] == "typing") == 2  # nothing streamed after the cut-over
    assert env.active_run() is None


def test_long_text_is_capped(world, bridge_env):
    env = bridge_env

    async def script(publish):
        env.clock["t"] += 2
        await publish("text_delta", text="a" * 25_000)
        await publish("done")

    world.run(_drive(env, script))
    streamed = next(x for x in env.wire.activities if x["type"] == "typing" and x["text"].startswith("a"))
    assert len(streamed["text"]) == chat.TEXT_CAP + len(chat.CAP_NOTE) and streamed["text"].endswith(chat.CAP_NOTE)
    assert len(env.wire.activities[-1]["text"]) == chat.TEXT_CAP + len(chat.CAP_NOTE)


def test_the_active_run_is_cleared_when_the_bridge_breaks_or_is_cancelled(world, bridge_env, monkeypatch):
    env = bridge_env

    async def broken(run_id):
        raise RuntimeError("boom")

    monkeypatch.setattr(chat, "_waiting_findings", broken)

    async def script(publish):
        await publish("done")

    world.run(_drive(env, script))  # relay_run swallows the failure
    assert env.active_run() is None

    async def cancel_it():
        world_row = env.row_id
        async with world.factory() as db:
            (await db.get(TeamsConversation, world_row)).active_run_id = str(env.run_id)
            await db.commit()
        task = asyncio.create_task(chat.relay_run(env.run_id, env.row_id))
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    world.run(cancel_it())
    assert env.active_run() is None


def test_the_findings_line_counts_without_showing_content(world, bridge_env, scene, monkeypatch):
    env = bridge_env

    async def waiting(run_id):
        return 2

    monkeypatch.setattr(chat, "_waiting_findings", waiting)

    async def script(publish):
        await publish("text_delta", text="Done.")
        await publish("done")

    world.run(_drive(env, script))
    card = env.wire.activities[-1]["attachments"][0]["content"]
    assert "2 findings are waiting for review in tret." in json.dumps(card)
    assert not any(a["type"] == "Action.Execute" for a in card["actions"])


# ── interrupted runs and the Phase 2 card ────────────────────────────────────
def _fire(world, scene, run_id):
    async def go():
        async with world.factory() as db:
            await notify.on_event(db, "run.settled", scene.ws, {"run_id": run_id})

    world.run(go())


def _set_active(world, run_id):
    async def go():
        async with world.factory() as db:
            row = (await db.execute(select(TeamsConversation).where(TeamsConversation.user_object_id == OID))).scalar_one()
            row.active_run_id = str(run_id)
            await db.commit()

    world.run(go())


@pytest.mark.parametrize("status,reply,expected", [
    ("completed", "The stored reply.", "The stored reply."),
    ("failed", "", "The run was interrupted. Send your message again."),
])
def test_an_interrupted_run_is_delivered_by_the_settle_sink(client, world, scene, ms, monkeypatch, status, reply, expected):
    run_id, _ = scene.run_with_findings(0, conversation=True, status=status)

    async def stored(_):
        return reply

    monkeypatch.setattr(chat, "run_reply_text", stored)
    _set_active(world, run_id)
    _fire(world, scene, run_id)
    assert json.loads(ms.send.calls[0].request.content)["text"] == expected
    assert _row(world).active_run_id is None
    assert len(ms.send.calls) == 1


def test_a_run_with_a_live_bridge_is_left_to_it(client, world, scene, ms):
    run_id, _ = scene.run_with_findings(0, conversation=True)
    _set_active(world, run_id)
    chat._live.add(str(run_id))
    try:
        _fire(world, scene, run_id)
    finally:
        chat._live.discard(str(run_id))
    assert not ms.send.calls and _row(world).active_run_id == str(run_id)


def test_a_bridged_run_gets_no_run_finished_card(client, world, scene, ms):
    from sqlalchemy import select as _select

    from tret.db.models import ExternalIdentity

    async def on():
        async with world.factory() as db:
            ident = (await db.execute(_select(ExternalIdentity).where(ExternalIdentity.user_id == scene.author))).scalar_one()
            ident.notify_prefs = {"run_finished": True}
            await db.commit()

    world.run(on())
    run_id, _ = scene.run_with_findings(0, conversation=True)
    _fire(world, scene, run_id)  # not from Teams: the Phase 2 card goes out
    assert len(ms.send.calls) == 1
    other_run, _ = scene.run_with_findings(0, conversation=True)
    chat._remember(str(other_run))
    _fire(world, scene, other_run)  # from Teams (bridge already finished): no second message
    assert len(ms.send.calls) == 1


# ── plumbing ─────────────────────────────────────────────────────────────────
def test_file_hosts_setting_validates_hostnames():
    from tret.config import Settings

    assert Settings(teams_file_hosts="").teams_file_hosts == ["sharepoint.com"]
    assert Settings(teams_file_hosts="a.example, b.example").teams_file_hosts == ["a.example", "b.example"]
    for bad in ("https://a.example", "*.a.example", "a.example/x"):
        with pytest.raises(ValueError):
            Settings(teams_file_hosts=bad)


def test_the_manifest_gets_chat_support_only_with_the_flag(tmp_path):
    import importlib.util
    import zipfile
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "integrations" / "teams" / "build_package.py"
    spec = importlib.util.spec_from_file_location("build_package_chat", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    base = ["--host", "app.example.com", "--client-id", "11111111-2222-4333-8444-555555555555",
            "--developer-name", "Example", "--website-url", "https://example.com",
            "--privacy-url", "https://example.com/p", "--terms-url", "https://example.com/t"]

    def build(*extra) -> dict:
        out = tmp_path / f"p{len(extra)}.zip"
        mod.build(mod.parse_args([*base, *extra, "--out", str(out)]))
        return json.loads(zipfile.ZipFile(out).read("manifest.json"))

    bot_id = "22222222-3333-4333-8444-666666666666"
    default = build()
    assert "bots" not in default
    # A personal tab only: a channel or group tab needs `supportsChannelFeatures`, which this
    # manifest version lacks, and Teams then refuses the whole package.
    assert "configurableTabs" not in default and "permissions" not in default
    assert "showLoadingIndicator" not in default
    assert [t["scopes"] for t in default["staticTabs"]] == [["personal"]]
    plain = build("--bot-id", bot_id)["bots"][0]
    assert plain["supportsFiles"] is False and "commandLists" not in plain
    chatty = build("--bot-id", bot_id, "--chat")["bots"][0]
    assert chatty["supportsFiles"] is True
    assert [c["title"] for c in chatty["commandLists"][0]["commands"]] == ["help", "new", "workspace", "stop"]
    with pytest.raises(mod.ValidationError):
        build("--chat")


def test_migration_for_the_chat_columns_on_sqlite(tmp_path):
    import importlib.util
    from pathlib import Path

    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    path = next((Path(__file__).resolve().parents[1] / "alembic" / "versions").glob("c5e8a1f4d927_*.py"))
    spec = importlib.util.spec_from_file_location("mig_c5e8", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.down_revision == "b7d3f9a2c641"
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'm.db'}")
    new = {"workspace_id", "chat_conversation_id", "active_run_id", "reply_to_id"}
    with engine.begin() as conn:
        for ddl in (
            "CREATE TABLE workspaces (id CHAR(32) PRIMARY KEY)",
            "CREATE TABLE conversations (id CHAR(32) PRIMARY KEY)",
            "CREATE TABLE teams_conversations (id CHAR(32) PRIMARY KEY, tenant_id TEXT, user_object_id TEXT, "
            "conversation_type TEXT, CONSTRAINT uq_teams_conversations_identity "
            "UNIQUE (tenant_id, user_object_id, conversation_type))",
        ):
            conn.execute(sa.text(ddl))
        with Operations.context(MigrationContext.configure(conn)):
            mod.upgrade()
        assert new <= {c["name"] for c in sa.inspect(conn).get_columns("teams_conversations")}
        assert "uq_teams_conversations_identity" in {
            u["name"] for u in sa.inspect(conn).get_unique_constraints("teams_conversations")
        }
        with Operations.context(MigrationContext.configure(conn)):
            mod.downgrade()
        assert not new & {c["name"] for c in sa.inspect(conn).get_columns("teams_conversations")}
        assert "uq_teams_conversations_identity" in {
            u["name"] for u in sa.inspect(conn).get_unique_constraints("teams_conversations")
        }


# ── touch-ups: start-up race, private addresses, silence, shutdown ───────────
def test_the_run_is_marked_as_started_from_teams_before_it_can_run(client, world, bridges, monkeypatch):
    import sqlite3

    seen: dict = {}

    def launching(run_id, conversation_id):
        # Called synchronously right before the execution task is created: what is
        # on disk NOW is what a run that settles immediately would find.
        con = sqlite3.connect(world.engine.url.database)
        try:
            (active,) = con.execute(
                "select active_run_id from teams_conversations where user_object_id = ?", (OID,)
            ).fetchone()
        finally:
            con.close()
        seen.update(active=active, run=str(run_id), from_teams=chat.was_started_from_teams(run_id),
                    live=str(run_id) in chat.live_bridges())

        async def nothing():
            return None

        return nothing()

    monkeypatch.setattr(chat_api, "_execute_and_record", launching)
    _msg(client, "hello")
    assert seen["active"] == seen["run"] and seen["from_teams"] is True and seen["live"] is True


def test_a_download_host_that_resolves_privately_is_refused(client, world, ms, bridges, monkeypatch):
    async def private(host):
        return ("10.0.0.5",)

    monkeypatch.setattr(guard, "_resolve", private)
    route = ms.get(url__regex=rf"https://{FILE_HOST}/.*").mock(return_value=httpx.Response(200, content=b"x"))
    _msg(client, "read this", attachments=[_file()])
    assert not route.calls and "I could not read notes.txt" in _sent_text(ms)
    assert _rows(world, Run) == [] and _rows(world, Document) == []


def test_a_run_that_is_silent_past_eight_minutes_still_cuts_over(world, bridge_env):
    env = bridge_env

    async def script(publish):
        env.clock["t"] += 2
        await publish("text_delta", text="So far.")
        env.clock["t"] += chat.STREAM_CUTOVER_SECONDS + 1
        await publish("ping")  # nothing but the bus's keepalive
        await publish("text_delta", text=" More.")
        await publish("done")

    world.run(_drive(env, script))
    a = env.wire.activities
    closed = next(x for x in a if x["type"] == "message" and x.get("entities"))
    assert closed["text"] == "So far." + chat.CUTOVER_NOTE
    assert a[-1]["text"] == "So far. More." and not a[-1].get("entities")


def test_shutdown_cancels_bridges_tells_the_person_and_clears_the_active_run(world, bridge_env):
    env = bridge_env

    async def go():
        task = chat.start_bridge(env.run_id, env.row_id)
        await asyncio.sleep(0.2)  # the stream is open, waiting for events
        assert str(env.run_id) in chat.live_bridges()
        await chat.drain_bridges(0.2)  # the run never finishes: the bridge is cancelled
        assert task.done() and str(env.run_id) not in chat.live_bridges()

    world.run(go())
    last = env.wire.activities[-1]
    assert last["text"] == chat.RESTART_TEXT and last["entities"][0]["streamType"] == "final"
    assert env.active_run() is None


def test_a_non_streaming_bridge_sends_a_plain_restart_message_on_shutdown(world, bridge_env):
    env = bridge_env

    async def go():
        task = chat.start_bridge(env.run_id, env.row_id, notice="Working…")
        await asyncio.sleep(0.2)
        await chat.drain_bridges(0.1)
        assert task.done()

    world.run(go())
    last = env.wire.activities[-1]
    assert last["text"] == chat.RESTART_TEXT and "entities" not in last and env.active_run() is None


def test_the_marker_is_cleared_before_the_run_stops_counting_as_live(world, bridge_env, monkeypatch):
    env = bridge_env
    seen = []
    real = chat._clear_active

    async def spying(row_id, run_id):
        seen.append(str(run_id) in chat._live)
        await real(row_id, run_id)

    monkeypatch.setattr(chat, "_clear_active", spying)

    async def script(publish):
        await publish("done")

    chat._live.add(str(env.run_id))
    world.run(_drive(env, script))
    assert seen == [True] and str(env.run_id) not in chat._live


@pytest.mark.parametrize("stored,expected", [("The stored answer.", "The stored answer."), ("", chat.INTERRUPTED_TEXT)])
def test_a_bus_that_ends_without_a_result_falls_back_to_the_stored_reply(world, bridge_env, monkeypatch, stored, expected):
    env = bridge_env

    class Empty:
        async def subscribe(self, run_id):
            for _ in ():
                yield _

    async def reply(_):
        return stored

    monkeypatch.setattr(chat, "get_event_bus", lambda: Empty())
    monkeypatch.setattr(chat, "run_reply_text", reply)
    world.run(chat.relay_run(env.run_id, env.row_id))
    assert env.wire.activities[-1]["text"] == expected and env.active_run() is None


# ── delivery only to people who are still entitled ───────────────────────────
def _remove_member(world, scene):
    async def go():
        async with world.factory() as db:
            await db.delete(await db.get(WorkspaceMember, (scene.a, scene.ws)))
            await db.commit()

    world.run(go())


def _switch_off(world, scene):
    async def go():
        async with world.factory() as db:
            (await db.get(Workspace, scene.ws)).settings = {"teams_notifications": False}
            await db.commit()

    world.run(go())


@pytest.mark.parametrize("lose_access", [_remove_member, _switch_off])
def test_access_lost_mid_run_means_no_content(world, bridge_env, scene, lose_access):
    env = bridge_env

    async def drive():
        task = asyncio.create_task(chat.relay_run(env.run_id, env.row_id))
        await asyncio.sleep(0.1)
        await env.bus.publish(env.run_id, RunEvent("text_delta", {"text": "CONFIDENTIAL ANSWER"}))
        await asyncio.sleep(0.1)
        await asyncio.get_running_loop().run_in_executor(None, lose_access, world, scene)
        await env.bus.publish(env.run_id, RunEvent("done", {}))
        await asyncio.wait_for(task, 10)

    world.run(drive())
    final = env.wire.activities[-1]
    assert final["text"] == chat.ENTITLEMENT_TEXT and final["entities"][0]["streamType"] == "final"
    assert "CONFIDENTIAL ANSWER" not in final["text"] and "attachments" not in final
    assert env.active_run() is None


def test_someone_who_lost_access_before_the_start_gets_nothing(world, bridge_env, scene):
    env = bridge_env
    _remove_member(world, scene)

    async def script(publish):
        await publish("text_delta", text="CONFIDENTIAL")
        await publish("done")

    world.run(_drive(env, script))
    assert env.wire.calls == [] and env.active_run() is None


def test_an_interrupted_run_is_not_delivered_to_a_disabled_user(client, world, scene, ms, monkeypatch):
    run_id, _ = scene.run_with_findings(0, conversation=True, status="completed")

    async def stored(_):
        return "CONFIDENTIAL"

    monkeypatch.setattr(chat, "run_reply_text", stored)
    _set_active(world, run_id)
    world.update_user(scene.a, disabled=True)
    _fire(world, scene, run_id)
    assert not ms.send.calls and _row(world).active_run_id is None


# ── background work, de-duplication, attachments, stop rules ─────────────────
def test_the_webhook_answers_before_the_download_and_the_run(client, world, ms, bridges):
    route = ms.get(url__regex=rf"https://{FILE_HOST}/.*").mock(return_value=httpx.Response(200, content=b"notes\n"))
    response = _msg(client, "read this", attachments=[_file()], drain=False)
    assert response.status_code == 200
    assert not route.calls and _rows(world, Run) == [] and _rows(world, Document) == []  # nothing yet
    _run_pending(client)
    assert route.called and len(_rows(world, Run)) == 1


def test_a_redelivered_message_starts_one_run(client, world, bridges):
    _msg(client, "hello", msg_id="same-id", drain=False)
    _msg(client, "hello", msg_id="same-id", drain=False)
    assert len(client.pending) == 1
    _run_pending(client)
    assert len(_rows(world, Run)) == 1


def test_the_redelivery_memory_is_bounded_and_expires(monkeypatch):
    chat._seen.clear()
    assert chat.accept_activity("a") and not chat.accept_activity("a") and chat.accept_activity(None)
    monkeypatch.setattr(chat, "_SEEN_MAX", 3)
    for i in range(6):
        chat.accept_activity(f"id-{i}")
    assert len(chat._seen) <= 4
    clock = {"t": 1000.0}
    monkeypatch.setattr(chat.time, "monotonic", lambda: clock["t"])
    chat._seen.clear()
    assert chat.accept_activity("x")
    clock["t"] += chat._SEEN_TTL + 1
    assert chat.accept_activity("x")


@pytest.mark.parametrize(
    "url",
    [
        "https://evilsharepoint.com/notes.txt",
        "https://sharepoint.com.evil.example/notes.txt",
        "https://contoso.sharepoint.com./notes.txt",
        "https://contoso.sharepoınt.com/notes.txt",
        "https://xn--sharepoint-q9a.com/notes.txt",
    ],
)
def test_look_alike_hosts_are_refused(client, world, ms, bridges, url):
    route = ms.get(url__regex=r".*").mock(return_value=httpx.Response(200, content=b"x"))
    _msg(client, "read this", attachments=[_file(url=url)])
    assert not route.calls and _rows(world, Run) == [] and "download address is not allowed" in _sent_text(ms)


def test_one_bad_address_stops_every_download(client, world, ms, bridges):
    route = ms.get(url__regex=r".*").mock(return_value=httpx.Response(200, content=b"x"))
    _msg(client, "read these", attachments=[_file("a.txt"), _file("b.txt", url="https://evil.example/b.txt")])
    assert not route.calls and _rows(world, Document) == []


def test_files_are_stored_all_or_nothing(client, world, ms, bridges):
    ms.get(url__regex=rf"https://{FILE_HOST}/a.*").mock(return_value=httpx.Response(200, content=b"first\n"))
    ms.get(url__regex=rf"https://{FILE_HOST}/b.*").mock(return_value=httpx.Response(200, content=b""))  # cannot be stored
    _msg(client, "read these", attachments=[
        _file("a.txt", url=f"https://{FILE_HOST}/a.txt"), _file("b.txt", url=f"https://{FILE_HOST}/b.txt")])
    assert _rows(world, Document) == [] and _rows(world, Run) == [] and "b.txt" in _sent_text(ms)


def test_a_failed_download_stores_nothing(client, world, ms, bridges):
    ms.get(url__regex=rf"https://{FILE_HOST}/a.*").mock(return_value=httpx.Response(200, content=b"first\n"))
    ms.get(url__regex=rf"https://{FILE_HOST}/b.*").mock(return_value=httpx.Response(404))
    _msg(client, "read these", attachments=[
        _file("a.txt", url=f"https://{FILE_HOST}/a.txt"), _file("b.txt", url=f"https://{FILE_HOST}/b.txt")])
    assert _rows(world, Document) == [] and _rows(world, Run) == []


def test_documents_are_removed_again_when_the_turn_cannot_start(client, world, ms, bridges, monkeypatch):
    ms.get(url__regex=rf"https://{FILE_HOST}/.*").mock(return_value=httpx.Response(200, content=b"notes\n"))

    async def busy(*a, **k):
        raise chat_api.ChatBusyError("run-1")

    monkeypatch.setattr(chat_api, "start_chat_turn", busy)
    _msg(client, "read this", attachments=[_file()])
    assert _rows(world, Document) == [] and "Still working on the last message." in _sent_text(ms)


def test_a_second_message_while_a_reply_is_live_gets_the_busy_card_even_after_new(client, world, ms, bridges):
    _msg(client, "one")
    ms.send.calls.reset()
    _msg(client, "new")
    _msg(client, "two")
    assert len(_rows(world, Run)) == 1 and "Still working on the last message." in _sent_text(ms)


def test_text_stop_needs_a_current_workspace(client, world, scene, ms, bridges, monkeypatch):
    engine = _FakeEngine()
    monkeypatch.setattr(runs_api, "get_harness_engine", lambda: engine)
    _msg(client, "hello")
    stranger = world.add_workspace(world.add_user("z@example.com"), name="Elsewhere", role="owner")

    async def move():
        async with world.factory() as db:
            (await db.execute(select(TeamsConversation).where(TeamsConversation.user_object_id == OID))).scalar_one().workspace_id = stranger
            await db.commit()

    world.run(move())
    ms.send.calls.reset()
    _msg(client, "stop")
    assert engine.cancelled == [] and "Nothing is running." in _sent_text(ms)


def test_the_stop_button_can_stop_a_web_started_run_of_the_same_session_and_person(client, world, scene, bridges, monkeypatch):
    engine = _FakeEngine()
    monkeypatch.setattr(runs_api, "get_harness_engine", lambda: engine)
    _msg(client, "hello")
    row = _row(world)
    other_user_run = uuid.uuid4()
    web_run = uuid.uuid4()

    async def seed():
        async with world.factory() as db:
            for rid, who in ((web_run, scene.a), (other_user_run, scene.b)):
                db.add(Run(id=rid, project_id=scene.project, harness_id=scene.harness, task_type="chat",
                           status="queued", created_by=who, conversation_id=row.chat_conversation_id))
            await db.commit()

    world.run(seed())
    refused = _click(client, "chat.stop", {"run_id": str(other_user_run)})
    assert "not running" in refused["value"] and engine.cancelled == []
    ok = _click(client, "chat.stop", {"run_id": str(web_run)})
    assert engine.cancelled == [web_run] and "Stopped." in json.dumps(ok["value"])


def test_the_shared_functions_are_what_both_the_route_and_the_bot_call(client, world, scene, bridges, monkeypatch):
    from tests.test_teams_auth import _cookie_for

    calls: list[str] = []
    real_create, real_start = chat_api.create_chat_session, chat_api.start_chat_turn

    async def create(*a, **k):
        calls.append("create")
        return await real_create(*a, **k)

    async def start(*a, **k):
        calls.append("start")
        return await real_start(*a, **k)

    monkeypatch.setattr(chat_api, "create_chat_session", create)
    monkeypatch.setattr(chat_api, "start_chat_turn", start)
    _msg(client, "from the bot")  # the bot path
    assert calls == ["create", "start"]
    calls.clear()
    cookies = {"tret_session": _cookie_for(world.get_user(scene.a))}
    headers = {"X-Tret-Workspace": str(scene.ws)}
    created = client.post("/api/chat", json={}, cookies=cookies, headers=headers)
    assert created.status_code == 200, created.text
    sent = client.post(f"/api/chat/{created.json()['id']}/messages", json={"text": "from the web"},
                       cookies=cookies, headers=headers)
    assert sent.status_code == 200, sent.text
    assert calls == ["create", "start"]  # the HTTP route path


# ── second review round ──────────────────────────────────────────────────────
def test_two_messages_back_to_back_start_one_run(client, world, ms, bridges):
    ms.get(url__regex=rf"https://{FILE_HOST}/.*").mock(return_value=httpx.Response(200, content=b"notes\n"))
    _msg(client, "first", attachments=[_file()], drain=False)  # a slow download is still ahead
    _msg(client, "second", drain=False)  # nothing started yet, no session yet
    assert len(client.pending) == 1 and "Still working on the last message." in _sent_text(ms)
    _run_pending(client)
    assert len(_rows(world, Conversation)) == 1 and len(_rows(world, Run)) == 1
    assert chat._starting == set()


def test_a_redelivery_never_gets_a_busy_reply(client, world, ms, bridges):
    _msg(client, "hello", msg_id="dup-1", drain=False)
    _msg(client, "hello", msg_id="dup-1", drain=False)
    assert len(client.pending) == 1 and not ms.send.calls


def test_the_same_activity_id_in_two_conversations_is_not_a_duplicate():
    chat._seen.clear()
    assert chat.accept_activity("conv-a|1") and chat.accept_activity("conv-b|1")


def test_drain_that_begins_during_the_download_stops_the_run(client, world, ms, bridges):
    def download(request):
        client.app.state.draining = True  # the shutdown starts while the file is coming down
        return httpx.Response(200, content=b"notes\n")

    ms.get(url__regex=rf"https://{FILE_HOST}/.*").mock(side_effect=download)
    _msg(client, "read this", attachments=[_file()])
    assert _rows(world, Run) == [] and _rows(world, Document) == []
    assert "tret is restarting. Try again in a minute." in _sent_text(ms)


def test_a_bridge_failure_after_marking_unmarks_the_run(client, world, bridges, monkeypatch):
    def broken(run_id, row_id, notice=None):
        raise RuntimeError("no bridge")

    monkeypatch.setattr(chat, "start_bridge", broken)
    _msg(client, "hello")
    assert chat._live == set() and chat._starting == set()


# ── the bridge never waits forever ───────────────────────────────────────────
def test_a_finished_run_with_nothing_on_the_bus_is_still_delivered(world, bridge_env, monkeypatch):
    env = bridge_env

    class Quiet:
        async def subscribe(self, run_id):
            yield RunEvent("ping")  # the keepalive; nothing else will ever come
            await asyncio.sleep(3600)

    async def finish():
        async with world.factory() as db:
            (await db.get(Run, env.run_id)).status = "completed"
            await db.commit()

    async def stored(_):
        return "The finished answer."

    world.run(finish())
    monkeypatch.setattr(chat, "get_event_bus", lambda: Quiet())
    monkeypatch.setattr(chat, "run_reply_text", stored)
    world.run(asyncio.wait_for(chat.relay_run(env.run_id, env.row_id), 10))
    assert env.wire.activities[-1]["text"] == "The finished answer." and env.active_run() is None


def test_a_failed_run_with_nothing_on_the_bus_says_it_failed(world, bridge_env, monkeypatch):
    env = bridge_env

    class Quiet:
        async def subscribe(self, run_id):
            yield RunEvent("ping")
            await asyncio.sleep(3600)

    async def fail():
        async with world.factory() as db:
            (await db.get(Run, env.run_id)).status = "failed"
            await db.commit()

    world.run(fail())
    monkeypatch.setattr(chat, "get_event_bus", lambda: Quiet())
    world.run(asyncio.wait_for(chat.relay_run(env.run_id, env.row_id), 10))
    assert env.wire.activities[-1]["text"] == chat.FAILED_TEXT


def test_losing_access_is_noticed_at_the_next_check_and_chunks_stop(world, bridge_env, scene):
    env = bridge_env

    async def drive():
        task = asyncio.create_task(chat.relay_run(env.run_id, env.row_id))
        await asyncio.sleep(0.1)
        env.clock["t"] += 2
        await env.bus.publish(env.run_id, RunEvent("text_delta", {"text": "first chunk"}))
        await asyncio.sleep(0.1)
        await asyncio.get_running_loop().run_in_executor(None, _remove_member, world, scene)
        await env.bus.publish(env.run_id, RunEvent("ping"))
        await asyncio.sleep(0.2)
        before = len(env.wire.calls)
        env.clock["t"] += 2
        await env.bus.publish(env.run_id, RunEvent("text_delta", {"text": " second chunk"}))
        await asyncio.wait_for(task, 10)
        return before

    before = world.run(drive())
    texts = [a["text"] for a in env.wire.activities]
    assert texts[-1] == chat.ENTITLEMENT_TEXT and before == len(env.wire.calls)  # nothing after the check
    assert "second chunk" not in " ".join(texts)


def test_the_subscription_is_in_place_before_the_opening_request(world, bridge_env, monkeypatch):
    env = bridge_env
    seen = {}
    real = env.wire.send_activity

    async def spying(service_url, conversation_id, activity, **kw):
        seen.setdefault("subscribers", env.bus.subscriber_count(env.run_id))
        return await real(service_url, conversation_id, activity, **kw)

    monkeypatch.setattr(connector, "send_activity", spying)

    async def script(publish):
        await publish("done")

    world.run(_drive(env, script))
    assert seen["subscribers"] == 1


def test_a_bridge_that_dies_unexpectedly_says_so_and_closes_the_stream(world, bridge_env, monkeypatch):
    env = bridge_env

    async def boom(_):
        raise RuntimeError("secret internals")

    monkeypatch.setattr(chat, "run_reply_text", boom)

    async def script(publish):
        await publish("text_delta", text="part")
        await publish("done")

    world.run(_drive(env, script))
    last = env.wire.activities[-1]
    assert last["text"] == chat.FAILED_TEXT and last["entities"][0]["streamType"] == "final"
    assert "secret" not in json.dumps(env.wire.activities) and env.active_run() is None


def test_shutdown_awaits_cancelled_message_tasks_and_the_notice(world, bridge_env):
    env = bridge_env

    async def go():
        async def slow_message():
            await asyncio.sleep(3600)

        work = chat.spawn_work(slow_message())
        task = chat.start_bridge(env.run_id, env.row_id)
        await asyncio.sleep(0.2)
        await chat.drain_bridges(0.1)
        assert work.done() and task.done() and not chat._notice_tasks

    world.run(go())


def test_stale_file_intake_temp_files_are_removed_at_startup(tmp_path, monkeypatch):
    import os
    import time

    monkeypatch.setenv("TRET_STORAGE_DIR", str(tmp_path))
    get_settings.cache_clear()
    old, fresh, other = tmp_path / ".incoming-teams-old.part", tmp_path / ".incoming-teams-new.part", tmp_path / "keep.txt"
    for f in (old, fresh, other):
        f.write_bytes(b"x")
    long_ago = time.time() - 7200
    os.utime(old, (long_ago, long_ago))
    os.utime(other, (long_ago, long_ago))
    try:
        assert chat.cleanup_stale_temp_files() == 1
    finally:
        get_settings.cache_clear()
    assert not old.exists() and fresh.exists() and other.exists()
