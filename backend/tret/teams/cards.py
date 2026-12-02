"""Adaptive Cards the bot sends. Pure functions returning dicts.

A card holds titles, names, counts and links ONLY. Never a finding's body,
document text or model output: Teams stores cards in the customer's tenant, so
what goes in one is a disclosure decision. Free text is truncated.
"""
from __future__ import annotations

import json
import re
import unicodedata
from urllib.parse import quote

from tret.config import Settings

SCHEMA = "http://adaptivecards.io/schemas/adaptive-card.json"
VERSION = "1.4"
MAX_TEXT = 200
# The personal tab's entityId in integrations/teams/manifest.template.json.
TAB_ENTITY_ID = "tret-home"
CARD_CONTENT_TYPE = "application/vnd.microsoft.card.adaptive"


# Findings that are NOT decided with one click from a card, only in tret: the
# approval does something (`connected_write` uploads a file, `package_map` starts
# packaging) or the content is a document someone should read first
# (`draft_section`). Everything else is a plain record (a verdict or finding).
REVIEW_IN_APP_SCHEMAS = ("connected_write", "package_map", "draft_section")

_MARKDOWN_CHARS = re.compile(r"[\[\]()*_~`<>\\]")
_DOT_TABLE = {0x3002: ".", 0xFF0E: ".", 0xFF61: "."}  # ideographic and fullwidth dots
_DIGIT_DOT_RUN = re.compile(r"[0-9.]+")
_DROP_CATEGORIES = frozenset({"Cf", "Cc", "Zl", "Zp"})
_ASCII_DIGITS = frozenset("0123456789")
ZWSP = "\u200b"  # inserted by `clean` after a dot inside a word


def clean(value: object, limit: int = MAX_TEXT) -> str:
    """The one sanitiser for every free-text value that goes into a card (titles,
    names, labels). Every step is linear in the (already truncated) input.

    The input is cut first, so a huge value cannot cost more than a short one.
    Newlines and tabs become spaces; control, format, line- and paragraph-separator
    characters (bidi overrides, zero-width characters) are dropped; Markdown and
    link syntax and `${` are removed; any whitespace-delimited token that holds a
    scheme (`://`, `:\\`) or starts with `www.` is removed. Then whitespace is
    folded and the text capped. Last, one U+200B ZERO WIDTH SPACE is inserted after
    every `&` (so an HTML entity cannot be decoded into a link) and after every dot
    (`.`; its CJK and fullwidth forms were turned into `.` first) that sits between
    two non-space characters, so a host (`evil.example`) is not one linkable token
    while the text still reads as typed. The one exception is the single dot of a
    number like `2.1` or `44.18`; `203.0.113.5` and `v1.2.3` get theirs. Insertion
    comes after the input's own format characters were dropped, so only these
    remain, and after the cap, so the result is at most `limit` plus the inserted
    characters."""
    text = str(value if value is not None else "")[: limit * 4]
    text = "".join(" " if ch in "\n\r\t\v\f" else ch for ch in text)
    text = "".join(ch for ch in text if unicodedata.category(ch) not in _DROP_CATEGORIES)
    # Lookalike dots first, so the `www.` and scheme filters below see them as dots.
    text = text.translate(_DOT_TABLE)
    text = _MARKDOWN_CHARS.sub(" ", text).replace("${", " ")
    kept = [
        t for t in text.split()
        if "://" not in t and ":\\" not in t and not t.lower().startswith("www.")
    ]
    text = " ".join(kept)
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    # A dot is exempt only when it is the ONLY dot in its run of digits and dots and
    # has a digit on each side ("2.1", "44.18"). "203.0.113.5", "1.2.3.4/x" and
    # "v1.2.3" have several, so every dot there is marked. One linear pass.
    exempt: set[int] = set()
    for run in _DIGIT_DOT_RUN.finditer(text):
        if run.group().count(".") == 1:
            i = run.start() + run.group().index(".")
            if 0 < i < len(text) - 1 and text[i - 1] in _ASCII_DIGITS and text[i + 1] in _ASCII_DIGITS:
                exempt.add(i)
    out: list[str] = []
    last = len(text) - 1
    for i, ch in enumerate(text):
        out.append(ch)
        if ch == "&":
            out.append(ZWSP)  # `&lt;` or `&#46;` cannot be decoded into markup or a link
        elif ch == ".":
            before, after = (text[i - 1] if i > 0 else " "), (text[i + 1] if i < last else " ")
            if not before.isspace() and not after.isspace() and i not in exempt:
                out.append(ZWSP)
    return "".join(out)


clip = clean


def open_link(settings: Settings, path: str) -> str:
    """A link to `path` inside tret: through the Teams tab when the manifest id is
    known, else straight to the app URL."""
    if settings.teams_manifest_id:
        context = quote(json.dumps({"subEntityId": path}, separators=(",", ":")), safe="")
        return (
            f"https://teams.microsoft.com/l/entity/{settings.teams_manifest_id}/"
            f"{TAB_ENTITY_ID}?context={context}"
        )
    return settings.app_url.strip().rstrip("/") + path


def finding_path(finding_id) -> str:
    return f"/approvals?finding={finding_id}"


def batch_path(batch_id) -> str:
    return f"/batches/{batch_id}"


def session_path(conversation_id) -> str:
    return f"/?session={conversation_id}"


def _card(body: list[dict], actions: list[dict] | None = None) -> dict:
    card: dict = {"type": "AdaptiveCard", "$schema": SCHEMA, "version": VERSION, "body": body}
    if actions:
        card["actions"] = actions
    return card


def _title(text: str) -> dict:
    return {"type": "TextBlock", "text": clip(text), "weight": "Bolder", "size": "Medium", "wrap": True}


def _text(text: str, **kw) -> dict:
    return {"type": "TextBlock", "text": clip(text, 400), "wrap": True, **kw}


def _facts(pairs: list[tuple[str, str]]) -> dict:
    return {"type": "FactSet", "facts": [{"title": k, "value": clip(v)} for k, v in pairs]}


def _open(url: str, title: str = "Open in tret") -> dict:
    return {"type": "Action.OpenUrl", "title": title, "url": url}


def approval_card(
    finding_title,
    schema_label,
    workspace_name,
    author_name,
    agent_name,
    open_url,
    finding_id,
    *,
    review_in_app: bool = False,
) -> dict:
    """`review_in_app` (see `REVIEW_IN_APP_SCHEMAS`): no decision buttons and no note
    field, only a link."""
    data = {"finding_id": str(finding_id)}
    facts = _facts(
        [
            ("Workspace", workspace_name),
            ("From", author_name),
            ("Agent", agent_name),
            ("Type", schema_label),
        ]
    )
    if review_in_app:
        return _card(
            [_title(f"Approval requested: {finding_title}"), facts, _text("Review this one in tret.")],
            [_open(open_url)],
        )
    return _card(
        [
            _title(f"Approval requested: {finding_title}"),
            facts,
            {
                "type": "Input.Text",
                "id": "note",
                "label": "Note (optional)",
                "maxLength": 2000,
                "isMultiline": True,
            },
        ],
        [
            {"type": "Action.Execute", "title": "Approve", "verb": "finding.approve", "data": dict(data), "style": "positive"},
            {"type": "Action.Execute", "title": "Reject", "verb": "finding.reject", "data": dict(data), "style": "destructive"},
            _open(open_url),
        ],
    )


def decided_card(finding_title, workspace_name, action, approver_name, decided_at_iso, open_url) -> dict:
    word = "Approved" if action == "approve" else "Rejected"
    return _card(
        [
            _title(clip(finding_title)),
            _text(f"{word} by {clip(approver_name)} on {clip(decided_at_iso, 40)}"),
            _facts([("Workspace", workspace_name)]),
        ],
        [_open(open_url)],
    )


def batch_card(batch_name, workspace_name, status, counts: dict, open_url) -> dict:
    labels = {
        "review": "waiting for review",
        "gate": "held at the gate",
        "completed": "completed",
        "failed": "failed",
    }
    rows = [(clip(k, 40), str(v)) for k, v in sorted(counts.items())]
    return _card(
        [
            _title(f"Batch {labels.get(status, status)}: {clip(batch_name)}"),
            _facts([("Workspace", workspace_name), *rows]),
        ],
        [_open(open_url)],
    )


def run_card(session_title, workspace_name, status, open_url) -> dict:
    return _card(
        [
            _title(f"Chat run {clip(status, 40).replace('_', ' ')}: {clip(session_title)}"),
            _facts([("Workspace", workspace_name)]),
        ],
        [_open(open_url)],
    )


def overflow_card(workspace_name, open_url) -> dict:
    return _card(
        [
            _title("More findings from this run are waiting for review."),
            _facts([("Workspace", workspace_name)]),
        ],
        [_open(open_url, "Open approvals")],
    )


def clean_identity(value: object, limit: int = 100) -> str:
    """A person's OWN tret display name or email, for a card sent only to them.

    Like `clean` it drops control and format characters, Markdown and link syntax
    (a word-internal underscore stays: it cannot start emphasis), `${`, and any
    token that holds a scheme, and it caps the length. Unlike `clean` it keeps the
    dots, so an email address reads as itself. Adaptive Cards 1.4 has no property
    that turns off link detection, so Teams may still show the address as a mailto
    link: that is the person's own address, in their own one-to-one chat, and
    nothing but the stored name or email ever reaches it."""
    text = str(value if value is not None else "")[: limit * 4]
    text = "".join(" " if ch in "\n\r\t\v\f" else ch for ch in text)
    text = "".join(ch for ch in text if unicodedata.category(ch) not in _DROP_CATEGORIES)
    text = text.replace("${", " ")
    out: list[str] = []
    for i, ch in enumerate(text):
        if ch == "_" and 0 < i < len(text) - 1 and text[i - 1].isalnum() and text[i + 1].isalnum():
            out.append(ch)
        elif _MARKDOWN_CHARS.match(ch):
            out.append(" ")
        else:
            out.append(ch)
    kept = [t for t in "".join(out).split() if "://" not in t and ":\\" not in t]
    text = " ".join(kept)
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def welcome_card(linked: bool, account, open_url, *, chat: bool = False) -> dict:
    """`account`: the tret account's display name (or email), not the Microsoft
    sign-in name. The second sentence says what is switched on."""
    if linked:
        what = (
            "Send a message here to talk to your agent, or type help."
            if chat
            else "Notification and approval cards will arrive here."
        )
        text = f"Connected to tret as {clean_identity(account) or 'your account'}. {what}"
        body = [_title("tret"), {"type": "TextBlock", "text": text, "wrap": True}]
    else:
        body = [_title("tret"), _text("Open the tret tab and connect your account to receive notifications.")]
    return _card(body, [_open(open_url, "Open tret")])


def help_card(commands: dict[str, str]) -> dict:
    """The command list: one fact per command, so each sits on its own line (text
    put through `clean` would fold the line breaks)."""
    return _card(
        [
            _text("Send a message to talk to your agent. To use a command, send the word on its own."),
            {"type": "FactSet", "facts": [{"title": name, "value": clean(what)} for name, what in commands.items()]},
        ]
    )


def notice_card(text) -> dict:
    return _card([_text(text)])


def workspace_picker_card(choices: list[tuple[str, str]]) -> dict:
    """`choices`: (workspace id, name). The click arrives as verb `chat.workspace`."""
    return _card(
        [
            _title("Which workspace?"),
            _text("Pick the workspace this chat works in, then send your message again."),
            {
                "type": "Input.ChoiceSet",
                "id": "workspace_id",
                "style": "compact",
                "isRequired": True,
                "value": choices[0][0] if choices else "",
                "choices": [{"title": clean(name, 100) or "workspace", "value": wid} for wid, name in choices],
            },
        ],
        [{"type": "Action.Execute", "title": "Use this workspace", "verb": "chat.workspace", "data": {}}],
    )


def message_action_card(choices: list[tuple[str, str]], selected: str) -> dict:
    """The "Send to tret" dialog. `choices`: (workspace id, name). Submitted with
    `Action.Submit` (the only action a message-extension dialog supports). It never
    carries the source message."""
    return _card(
        [
            _text("tret will reply in your chat with the bot."),
            {
                "type": "Input.ChoiceSet",
                "id": "workspace_id",
                "label": "Workspace",
                "style": "compact",
                "isRequired": True,
                "value": selected,
                "choices": [{"title": clean(name, 100) or "workspace", "value": wid} for wid, name in choices],
            },
            {
                "type": "Input.Text",
                "id": "instruction",
                "label": "Instruction",
                "isMultiline": True,
                "maxLength": 2000,
                "placeholder": "What should tret do with this message?",
            },
        ],
        [{"type": "Action.Submit", "title": "Send"}],
    )


def busy_card(run_id) -> dict:
    return _card(
        [_text("Still working on the last message.")],
        [{"type": "Action.Execute", "title": "Stop", "verb": "chat.stop", "data": {"run_id": str(run_id)}}],
    )


def answer_card(open_url: str, waiting_findings: int = 0) -> dict:
    """Sent with the final answer: one button to the session, and a count (never
    content) when the run left findings waiting for review."""
    body: list[dict] = []
    if waiting_findings > 0:
        noun = "finding is" if waiting_findings == 1 else "findings are"
        body.append(_text(f"{int(waiting_findings)} {noun} waiting for review in tret."))
    return _card(body, [_open(open_url)])


def as_attachment(card: dict) -> dict:
    return {"contentType": CARD_CONTENT_TYPE, "content": card}


def message_activity(card: dict) -> dict:
    return {"type": "message", "attachments": [as_attachment(card)]}
