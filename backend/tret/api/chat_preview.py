"""R19: serve one HTML block of a chat reply as its own sandboxed document.

The app's global CSP gives a `srcdoc` iframe `script-src 'self'`, so the tabs and
buttons in a member's HTML deck never run inline. Instead the SPA frames (or
opens) this URL:

    GET /api/chat/{conversation_id}/preview?message=<int>&block=<int>

`message` addresses the reply's FIRST message; a reply continued with "Continue"
is read as its content joined with the continuation messages (`message_text`).

The response carries its own CSP with the `sandbox` directive (opaque origin,
scripts allowed, no network, no forms), so the deliverable's scripts never run
with the app's origin even when the URL is opened top-level. The block is read
server-side from the stored assistant message; nothing from the query string is
ever echoed into the document.
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from tret.api.auth import current_user
from tret.api.workspace import WorkspaceContext, current_workspace, project_in_workspace
from tret.db.engine import get_db
from tret.db.models import Conversation, User

router = APIRouter(prefix="/api/chat", tags=["chat"])

PREVIEW_CSP = (
    "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline'; "
    "style-src 'unsafe-inline'; img-src data: blob:; font-src data:; media-src data:; "
    "connect-src 'none'; form-action 'none'; base-uri 'none'; frame-ancestors 'self'"
)

# The renderer (frontend/src/components/shared/MarkdownDoc.tsx) is the source of
# truth for which fences are HTML blocks, and the preview/save endpoints must
# index blocks the way it does. Its rules, mirrored exactly:
#   open   `^\s*```+\s*([\w+-]*)\s*$` on the right-trimmed line: any indent, 3+
#          backticks, and an info string that is ONE word of [A-Za-z0-9_+-]
#          (so "```html title=x" is not a fence at all);
#   close  the next line that is only backticks (3+, any indent, any length,
#          whatever the opener's length was);
#   an unclosed final fence runs to the end of the text;
#   a block is HTML when its word is html/htm, case-insensitively;
#   a reply that begins with a full HTML document is one block (its trimmed text).
_FENCE_OPEN = re.compile(r"\s*```+\s*([A-Za-z0-9_+-]*)\s*")
_FENCE_CLOSE = re.compile(r"\s*```+\s*")
_DOC_START = re.compile(r"\s*(<!doctype\s+html[^>]*>|<html[\s>])", re.IGNORECASE)


@dataclass(frozen=True)
class Fence:
    """One fenced block of a reply: its 0-based index among ALL fences, its
    (lower-cased) language word, and its body."""

    index: int
    lang: str
    body: str
    # Character offset of the opening fence line in the content as given.
    start: int = 0


def fenced_blocks(content: str) -> list[Fence]:
    """Every fenced block of a reply, in document order (any language), indexed
    the way MarkdownDoc.tsx counts them. A reply that is itself an HTML document
    is one `html` fence."""
    content = content or ""
    if _DOC_START.match(content):
        return [Fence(0, "html", content.strip())]
    # Split on the same line breaks as before (\r\n, \r, \n) but remember where
    # each line starts, so a fence can be traced back to the part it began in.
    lines: list[str] = []
    starts: list[int] = []
    pos = 0
    for m in re.finditer(r"\r\n?|\n", content):
        lines.append(content[pos : m.start()])
        starts.append(pos)
        pos = m.end()
    lines.append(content[pos:])
    starts.append(pos)
    blocks: list[Fence] = []
    i = 0
    while i < len(lines):
        m = _FENCE_OPEN.fullmatch(lines[i].rstrip())
        open_at = starts[i]
        i += 1
        if not m:
            continue
        body: list[str] = []
        while i < len(lines) and not _FENCE_CLOSE.fullmatch(lines[i].rstrip()):
            body.append(lines[i])
            i += 1
        i += 1  # the closing fence (or past the end for an unclosed one)
        blocks.append(Fence(len(blocks), m.group(1).lower(), "\n".join(body), open_at))
    return blocks


def html_blocks(content: str) -> list[str]:
    """The HTML blocks of a reply, in order: fenced ```html/```htm blocks, or the
    whole content as block 0 when the reply is itself an HTML document."""
    return [f.body for f in fenced_blocks(content) if f.lang in ("html", "htm")]


# Fence language -> (file extension, content type) for the blocks a member can
# save. Anything else (python, css, ...) is displayed but not saveable.
SAVEABLE_FENCES: dict[str, tuple[str, str]] = {
    "html": ("html", "text/html"),
    "htm": ("html", "text/html"),
    "md": ("md", "text/markdown"),
    "markdown": ("md", "text/markdown"),
    "csv": ("csv", "text/csv"),
    "json": ("json", "application/json"),
    "txt": ("txt", "text/plain"),
    "text": ("txt", "text/plain"),
}


def joined_message(messages: list[dict], index: int) -> tuple[str, list[tuple[int, int]]] | None:
    """`message_text` plus where each part starts: `(text, [(offset, message_index), ...])`
    in order, so a character offset in the joined text maps back to the message
    (and so the run) it was written in. None when there is no such assistant message."""
    if index < 0 or index >= len(messages) or messages[index].get("role") != "assistant":
        return None
    parts = [messages[index].get("content") or ""]
    origins = [(0, index)]
    length = len(parts[0])
    i = index + 1
    while i < len(messages) and messages[i].get("continuation"):
        if messages[i].get("role") == "assistant":
            piece = messages[i].get("content") or ""
            origins.append((length, i))
            parts.append(piece)
            length += len(piece)
        i += 1
    return "".join(parts), origins


def message_text(messages: list[dict], index: int) -> str | None:
    """The text of assistant message `index` as the member sees it: its own
    content joined with the continuation replies that immediately follow it
    (the user-side "continue" prompts between them are skipped), so a block that
    was cut off mid-fence is whole and block indices match the rendered reply.
    None when there is no such assistant message."""
    joined = joined_message(messages, index)
    return None if joined is None else joined[0]


def origin_message(origins: list[tuple[int, int]], offset: int) -> int:
    """The index of the message whose part of a joined reply contains `offset`."""
    owner = origins[0][1]
    for start, msg_index in origins:
        if start <= offset:
            owner = msg_index
    return owner


@router.get("/{conversation_id}/preview")
async def preview_html_block(
    conversation_id: uuid.UUID,
    message: int = Query(ge=0),
    block: int = Query(default=0, ge=0),
    user: User = Depends(current_user),
    ctx: WorkspaceContext = Depends(current_workspace),
    db: AsyncSession = Depends(get_db),
):
    conv = await db.get(Conversation, conversation_id)
    if conv is None or await project_in_workspace(db, conv.project_id, ctx.id) is None:
        raise HTTPException(404, "Conversation not found")
    text = message_text(conv.messages or [], message)
    if text is None:
        raise HTTPException(404, "Message not found")
    blocks = html_blocks(text)
    if block >= len(blocks):
        raise HTTPException(404, "HTML block not found")
    return Response(
        content=blocks[block],
        media_type="text/html",
        headers={
            "Content-Security-Policy": PREVIEW_CSP,
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Cache-Control": "no-store",
            # SecurityHeadersMiddleware adds `X-Frame-Options: DENY` to any
            # response lacking one, which would stop the app framing this
            # page. Setting our own keeps it (and the CSP) from being touched.
            "X-Frame-Options": "SAMEORIGIN",
        },
    )
