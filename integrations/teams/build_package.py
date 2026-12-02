#!/usr/bin/env python3
"""Build the tret Microsoft Teams app package (a zip with manifest.json and icons).

Standard library only. See docs/teams.md.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import uuid
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
GUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
HOST_RE = re.compile(
    r"^(?=.{1,253}$)([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
NAME_SHORT_MAX = 30
NAME_FULL_MAX = 100
DESC_SHORT_MAX = 80
DESC_FULL_MAX = 4000
# Namespace for the deterministic default Teams app id (uuid5 of the host).
APP_ID_NAMESPACE = uuid.NAMESPACE_DNS


class ValidationError(Exception):
    pass


def check_guid(value: str, label: str) -> str:
    if not GUID_RE.match(value):
        raise ValidationError(f"{label} must be a GUID like 11111111-2222-3333-4444-555555555555, got {value!r}")
    return value.lower()


def check_host(value: str) -> str:
    if "://" in value or "/" in value or ":" in value or "?" in value or "#" in value or " " in value:
        raise ValidationError(
            f"--host must be a bare hostname such as app.example.com (no scheme, port or path), got {value!r}"
        )
    if not HOST_RE.match(value) or "." not in value:
        raise ValidationError(f"--host must be a public hostname such as app.example.com, got {value!r}")
    return value.lower()


def check_https(value: str, label: str) -> str:
    m = re.match(r"^https://([^/\s?#]+)(/[^\s]*)?$", value)
    if not m:
        raise ValidationError(f"{label} must be an https:// URL, got {value!r}")
    return value


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Build the tret Microsoft Teams app package.",
        epilog=(
            "The developer name and the website, privacy and terms URLs are required "
            "because Teams checks them when the app is submitted or approved, and they "
            "must point at real pages that belong to you. This script does not invent them."
        ),
    )
    p.add_argument("--host", required=True, help="public hostname of your tret, e.g. app.example.com (no scheme or path)")
    p.add_argument("--client-id", required=True, help="Application (client) ID of the Microsoft Entra app registration (GUID)")
    p.add_argument(
        "--app-id", "--manifest-id", dest="app_id",
        help="Teams app (manifest) id (GUID). Default: a stable UUID derived from the host. "
        "Put the same value in TRET_TEAMS_MANIFEST_ID",
    )
    p.add_argument(
        "--bot-id",
        help="Application (client) ID of the Azure Bot (GUID). Adds a personal-scope bot to the "
        "manifest (needed for Teams notifications and approval cards). Omit for a tab-only app",
    )
    p.add_argument("--app-id-uri", help="Application ID URI. Default: api://<host>/botid-<client id>")
    p.add_argument("--name", default="tret", help="app name shown in Teams, at most 30 characters (default: tret)")
    p.add_argument("--version", default="1.0.0", help="package version, x.y.z (default: 1.0.0)")
    p.add_argument("--developer-name", required=True, help="developer or organisation name shown in Teams (required)")
    p.add_argument("--website-url", required=True, help="https URL of your website (required by Teams)")
    p.add_argument("--privacy-url", required=True, help="https URL of your privacy statement (required by Teams)")
    p.add_argument("--terms-url", required=True, help="https URL of your terms of use (required by Teams)")
    p.add_argument(
        "--chat",
        action="store_true",
        help="for the conversational bot (TRET_TEAMS_BOT_CHAT): let the bot receive files and list "
        "its commands (help, new, workspace, stop). Needs --bot-id",
    )
    p.add_argument(
        "--message-action",
        action="store_true",
        help="add the \"Send to tret\" message action (TRET_TEAMS_BOT_MESSAGE_ACTION). Needs "
        "--bot-id and --chat",
    )
    p.add_argument("--out", default="tret-teams.zip", help="output zip path (default: tret-teams.zip)")
    return p.parse_args(argv)


def build(args: argparse.Namespace) -> Path:
    host = check_host(args.host)
    client_id = check_guid(args.client_id, "--client-id")
    app_id = check_guid(args.app_id, "--app-id") if args.app_id else str(uuid.uuid5(APP_ID_NAMESPACE, host))
    app_id_uri = args.app_id_uri or f"api://{host}/botid-{client_id}"
    if not re.match(r"^api://\S+$", app_id_uri):
        raise ValidationError(f"--app-id-uri must start with api://, got {app_id_uri!r}")
    if not VERSION_RE.match(args.version):
        raise ValidationError(f"--version must look like 1.0.0, got {args.version!r}")
    name = args.name.strip()
    if not name or len(name) > NAME_SHORT_MAX:
        raise ValidationError(f"--name must be 1 to {NAME_SHORT_MAX} characters, got {len(name)}")
    dev = args.developer_name.strip()
    if not dev or len(dev) > 32:
        raise ValidationError("--developer-name must be 1 to 32 characters")
    website = check_https(args.website_url, "--website-url")
    privacy = check_https(args.privacy_url, "--privacy-url")
    terms = check_https(args.terms_url, "--terms-url")

    values = {
        "APP_ID": app_id,
        "CLIENT_ID": client_id,
        "HOST": host,
        "APP_ID_URI": app_id_uri,
        "VERSION": args.version,
        "DEVELOPER_NAME": dev,
        "WEBSITE_URL": website,
        "PRIVACY_URL": privacy,
        "TERMS_URL": terms,
        "APP_NAME": name,
    }
    text = (HERE / "manifest.template.json").read_text(encoding="utf-8")
    # Substitute through JSON escaping so quotes or backslashes in a value cannot break the file.
    for key, val in values.items():
        text = text.replace("{{" + key + "}}", json.dumps(val)[1:-1])
    leftover = re.findall(r"\{\{[A-Z_]+\}\}", text)
    if leftover:
        raise ValidationError(f"template placeholders left unfilled: {', '.join(sorted(set(leftover)))}")
    try:
        manifest = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValidationError(f"filled manifest is not valid JSON: {exc}") from exc

    if args.chat and not args.bot_id:
        raise ValidationError("--chat needs --bot-id")
    if args.message_action and not (args.bot_id and args.chat):
        raise ValidationError("--message-action needs --bot-id and --chat")
    if args.bot_id:
        manifest["bots"] = [
            {
                "botId": check_guid(args.bot_id, "--bot-id"),
                "scopes": ["personal"],
                "supportsFiles": False,
                "isNotificationOnly": False,
            }
        ]
        if args.chat:
            bot = manifest["bots"][0]
            bot["supportsFiles"] = True
            bot["commandLists"] = [
                {
                    "scopes": ["personal"],
                    "commands": [
                        {"title": "help", "description": "List the commands"},
                        {"title": "new", "description": "Start a new session"},
                        {"title": "workspace", "description": "Choose the workspace"},
                        {"title": "stop", "description": "Stop the reply being written"},
                    ],
                }
            ]
        if args.message_action:
            manifest["composeExtensions"] = [
                {
                    "botId": check_guid(args.bot_id, "--bot-id"),
                    "commands": [
                        {
                            "id": "sendToTret",
                            "type": "action",
                            "title": "Send to tret",
                            "description": "Start a tret session from this message",
                            "context": ["message"],
                            "fetchTask": True,
                        }
                    ],
                }
            ]

    limits = [
        ("name.short", manifest["name"]["short"], NAME_SHORT_MAX),
        ("name.full", manifest["name"]["full"], NAME_FULL_MAX),
        ("description.short", manifest["description"]["short"], DESC_SHORT_MAX),
        ("description.full", manifest["description"]["full"], DESC_FULL_MAX),
    ]
    for label, val, limit in limits:
        if len(val) > limit:
            raise ValidationError(f"manifest {label} is {len(val)} characters, the limit is {limit}")

    icons = {}
    for fname in ("color.png", "outline.png"):
        path = HERE / fname
        if not path.is_file():
            raise ValidationError(f"missing icon file {path}")
        icons[fname] = path.read_bytes()

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps(manifest, indent=2) + "\n")
        for fname, data in icons.items():
            z.writestr(fname, data)
    return out


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        out = build(args)
    except ValidationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"Wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
