"""Invite email: transactional mail at launch, copy-link always available.

`TRET_EMAIL_MODE` (config.py) picks how — `off` (default, every self-hosted
deployment) | `resend` | `smtp` — and `send_invite_email` never raises and
never blocks invite creation on the outcome: `api/workspaces.py`'s
`POST /{workspace_id}/invites` always returns the invite link itself
regardless of what this module does, so a misconfigured or down mail
provider degrades to copy-link, not a 500.

**Egress.** The `resend` path is `api/oidc.py`'s pattern verbatim: never bare
`httpx`, always `tret.net.build_client`, with a `ClassPolicy` scoped to
Resend's one fixed host and gated by the master `TRET_EGRESS` switch. Like
oidc.py's `_EGRESS_CLASS = "oidc"`, `"email"` here is an audit-log label only
— not one of the five operator-facing classes `GET /api/settings/egress`
reports, because there is nothing to switch independently of "is this
deployment on the internet at all" (an operator-configured fixed destination,
never a model- or document-chosen one).

The `smtp` path has no HTTP client to route through that same chokepoint at
all — SMTP is a plain-socket protocol — so the one `smtplib` call it needs
lives in `tret.net.smtp`, the one module outside this file allowed to import
it, and is gated by the same master switch there.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

import httpx

from tret.config import get_settings
from tret.net import EgressDenied, build_client
from tret.net.policy import MODE_OFF, MODE_ON, VERIFY_NONE, ClassPolicy
from tret.net.smtp import SmtpError, send_smtp_message

log = logging.getLogger("tret.mailer")

_EGRESS_CLASS = "email"  # audit-log label only — see module docstring
_RESEND_URL = "https://api.resend.com/emails"
_RESEND_HOST = "api.resend.com"


@dataclass
class SendResult:
    """What `send_invite_email` always returns, whatever went wrong (or
    right): the caller — `api/workspaces.py` — surfaces `sent` so the UI can
    tell a person "we emailed it" vs. "here's the link to send yourself"."""

    sent: bool
    detail: str | None = None  # human-readable: why not, or None when sent


def _resend_policy() -> ClassPolicy:
    """A one-host allowlist scoped to Resend's fixed API endpoint — see
    api/oidc.py's `_oidc_policy` for the identical reasoning: this is an
    operator-configured destination (the mode itself, `TRET_EMAIL_MODE=resend`),
    never a model- or document-chosen one, so `VERIFY_NONE` applies exactly as
    it does there."""
    return ClassPolicy(
        name=_EGRESS_CLASS,
        mode=MODE_OFF if get_settings().egress.strip().lower() == "off" else MODE_ON,
        allow_hosts=frozenset({_RESEND_HOST}),
        allow_http=False,
        standard_ports_only=True,
        verify_addresses=VERIFY_NONE,
        max_bytes=0,
        timeout_seconds=15.0,
    )


def _plaintext_body(workspace_name: str, invite_url: str, invited_by_name: str) -> str:
    return (
        f"{invited_by_name} invited you to join {workspace_name} on tret.\n\n"
        f"Accept the invite: {invite_url}\n\n"
        "If you weren't expecting this, you can safely ignore this email."
    )


async def _send_via_resend(to: str, subject: str, text: str) -> SendResult:
    settings = get_settings()
    if not (settings.resend_api_key and settings.email_from):
        log.warning("TRET_EMAIL_MODE=resend but TRET_RESEND_API_KEY or TRET_EMAIL_FROM is unset")
        return SendResult(sent=False, detail="email sending is not configured")
    try:
        async with build_client(_EGRESS_CLASS, policy=_resend_policy(), timeout=15.0) as client:
            response = await client.post(
                _RESEND_URL,
                json={"from": settings.email_from, "to": [to], "subject": subject, "text": text},
                headers={"Authorization": f"Bearer {settings.resend_api_key}"},
            )
            response.raise_for_status()
        return SendResult(sent=True)
    except EgressDenied as exc:
        log.warning("invite email not sent: egress denied: %s", exc)
        return SendResult(sent=False, detail=str(exc))
    except httpx.HTTPError as exc:
        log.warning("invite email not sent: %s", exc)
        return SendResult(sent=False, detail=str(exc))


async def _send_via_smtp(to: str, subject: str, text: str) -> SendResult:
    settings = get_settings()
    if not (settings.smtp_host and settings.email_from):
        log.warning("TRET_EMAIL_MODE=smtp but TRET_SMTP_HOST or TRET_EMAIL_FROM is unset")
        return SendResult(sent=False, detail="email sending is not configured")
    try:
        await send_smtp_message(
            host=settings.smtp_host,
            port=settings.smtp_port,
            username=settings.smtp_username,
            password=settings.smtp_password,
            use_tls=settings.smtp_tls,
            from_addr=settings.email_from,
            to_addr=to,
            subject=subject,
            body=text,
        )
        return SendResult(sent=True)
    except SmtpError as exc:
        log.warning("invite email not sent: %s", exc)
        return SendResult(sent=False, detail=str(exc))


SUBJECT_MAX_CHARS = 200


def clean_subject(subject: str) -> str:
    """One header line: control characters (CR/LF included) become spaces, runs of
    whitespace collapse, and the result is capped. A subject can carry a workspace
    name or an email address, and a header with a line break in it is refused by
    the SMTP path (no injection, but the email would be lost)."""
    flat = "".join(" " if ord(ch) < 32 or ord(ch) == 127 else ch for ch in subject)
    flat = " ".join(flat.split())
    if len(flat) > SUBJECT_MAX_CHARS:
        flat = flat[: SUBJECT_MAX_CHARS - 1].rstrip() + "…"
    return flat


async def send_email(to: str, subject: str, text: str) -> SendResult:
    """Send one plain-text email if `TRET_EMAIL_MODE` is configured for it.

    Never raises: every failure — unconfigured, egress denied, the provider
    down, a relay refusing the connection — is caught and folded into
    `SendResult(sent=False, ...)`. Callers (an invite, an operator
    notification) have already done their real work by the time this runs; an
    email that fails to send must never undo it.
    """
    mode = get_settings().email_mode
    if mode == "off":
        return SendResult(sent=False, detail="email sending is not configured")
    subject = clean_subject(subject)
    try:
        if mode == "resend":
            return await _send_via_resend(to, subject, text)
        if mode == "smtp":
            return await _send_via_smtp(to, subject, text)
    except Exception:  # noqa: BLE001 - a mail failure must never fail the caller
        log.exception("email send raised unexpectedly")
    return SendResult(sent=False, detail="email sending is not configured")


async def send_invite_email(
    to: str, workspace_name: str, invite_url: str, invited_by_name: str
) -> SendResult:
    """Send one invite email if `TRET_EMAIL_MODE` is configured for it.

    Never raises (see `send_email`). The invite row and its copy-link are
    already created by the time this is called (see api/workspaces.py).
    """
    subject = f"You've been invited to {workspace_name} on tret"
    text = _plaintext_body(workspace_name, invite_url, invited_by_name)
    return await send_email(to, subject, text)


# ── operator notifications ───────────────────────────────────────────────────
# Fire-and-forget mail to the deployment's operator(s) — a new sign-up, a
# payment received. `TRET_OPERATOR_NOTIFY_TO` empty (the default, every
# self-hosted deployment) means off.
_pending_notifications: set[asyncio.Task] = set()


def operator_recipients() -> list[str]:
    """`TRET_OPERATOR_NOTIFY_TO` parsed: comma-separated, stripped, deduped
    (case-insensitively, first spelling wins), blanks dropped."""
    seen: set[str] = set()
    out: list[str] = []
    for part in get_settings().operator_notify_to.split(","):
        addr = part.strip()
        if addr and addr.lower() not in seen:
            seen.add(addr.lower())
            out.append(addr)
    return out


async def _notify_all(recipients: list[str], subject: str, text: str) -> None:
    for addr in recipients:
        try:
            result = await send_email(addr, subject, text)
            if not result.sent:
                log.warning("operator notification to %s not sent: %s", addr, result.detail)
        except Exception:  # noqa: BLE001 - never let a notification escape its task
            log.exception("operator notification raised unexpectedly")


def notify_operators_soon(subject: str, text: str) -> None:
    """Schedule one email per operator recipient in the background and return
    immediately. A no-op when there are no recipients, `TRET_EMAIL_MODE` is
    off, or there is no running event loop. Never raises."""
    try:
        if get_settings().email_mode == "off":
            return
        recipients = operator_recipients()
        if not recipients:
            return
        task = asyncio.get_running_loop().create_task(_notify_all(recipients, subject, text))
        _pending_notifications.add(task)  # strong ref: the loop only keeps weak ones
        task.add_done_callback(_pending_notifications.discard)
    except Exception:  # noqa: BLE001 - a notification must never fail its caller
        log.exception("could not schedule operator notification")


async def drain_operator_notifications() -> None:
    """Wait for every scheduled notification to finish. For tests."""
    while _pending_notifications:
        await asyncio.gather(*list(_pending_notifications), return_exceptions=True)


__all__ = [
    "SendResult",
    "clean_subject",
    "drain_operator_notifications",
    "notify_operators_soon",
    "operator_recipients",
    "send_email",
    "send_invite_email",
]
