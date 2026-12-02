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
_DOTS = frozenset(".\u3002\uff0e\uff61")
_DROP_CATEGORIES = frozenset({"Cf", "Cc", "Zl", "Zp"})


def clean(value: object, limit: int = MAX_TEXT) -> str:
    """The one sanitiser for every free-text value that goes into a card (titles,
    names, labels). Every step is linear in the (already truncated) input.

    The input is cut first, so a huge value cannot cost more than a short one.
    Newlines and tabs become spaces; control, format, line- and paragraph-separator
    characters (bidi overrides, zero-width characters) are dropped; Markdown and
    link syntax and `${` are removed; any whitespace-delimited token that holds a
    scheme (`://`, `:\\`) or starts with `www.` is removed; and EVERY dot-like
    character between two non-space characters (`.` and its CJK and fullwidth
    forms) becomes ` . `, so no host (names, IPs, IDN) can auto-link. Then
    whitespace is folded and the text truncated."""
    text = str(value if value is not None else "")[: limit * 4]
    text = "".join(" " if ch in "\n\r\t\v\f" else ch for ch in text)
    text = "".join(ch for ch in text if unicodedata.category(ch) not in _DROP_CATEGORIES)
    text = _MARKDOWN_CHARS.sub(" ", text).replace("${", " ")
    kept = [
        t for t in text.split()
        if "://" not in t and ":\\" not in t and not t.lower().startswith("www.")
    ]
    text = " ".join(kept)
    out: list[str] = []
    last = len(text) - 1
    for i, ch in enumerate(text):
        if ch in _DOTS and 0 < i < last and not text[i - 1].isspace() and not text[i + 1].isspace():
            out.append(" . ")
        else:
            out.append(ch)
    text = " ".join("".join(out).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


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


def welcome_card(linked: bool, label, open_url) -> dict:
    text = (
        f"Connected as {clip(label, 100)}. Approval cards will arrive here."
        if linked
        else "Open the tret tab and connect your account to receive notifications."
    )
    return _card([_title("tret"), _text(text)], [_open(open_url, "Open tret")])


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
