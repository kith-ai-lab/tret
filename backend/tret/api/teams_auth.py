"""Sign-in for the Microsoft Teams tab: a third, opt-in way into the API next
to the `tret_session` cookie (api/auth.py) and OIDC bearer tokens
(api/oidc_bearer.py).

tret runs inside Teams as a personal tab (an iframe). Third-party cookies are
unreliable there, so the tab cannot count on the cookie session. Instead the
page asks the Teams client for an Entra access token (Teams SSO), posts it to
`POST /api/auth/teams/session`, and gets back a short-lived tret session token
that it sends as `Authorization: Bearer tts_...` from then on. `current_user`
recognises the `tts_` prefix.

Disabled by default: `settings.teams_client_id` empty (see `teams_enabled`)
means the router is never mounted and a `tts_` credential is ignored, so a
deployment that does not set it is unaffected.

**Multi-tenant token verification.** The Teams app registration is
multi-tenant, so one signing-key set (the `common` JWKS) signs tokens for every
tenant. A valid signature therefore proves only "Microsoft issued this", not
"for the tenant we expect": `iss` is validated against the `tid` claim *of the
same token* (`https://login.microsoftonline.com/{tid}/v2.0`, or for access
tokens also the v1 `https://sts.windows.net/{tid}/`), and the optional tenant
allowlist is checked on that same `tid`. The identity is `(tid, oid)` --
immutable ids, never an email or UPN, which an admin can rename or reassign.
The access token must also have been requested by a known Microsoft client
application (`azp` for v2 tokens, `appid` for v1; `KNOWN_CLIENT_IDS` plus
`TRET_TEAMS_EXTRA_CLIENT_IDS`): Teams SSO tokens are only ever issued to those
pre-authorized hosts, so a token minted for tret by some other application is
refused.

**No JIT provisioning, no linking by email.** A verified Entra token never
creates an account and is never matched to one by an email-ish claim. A Teams
identity must be linked explicitly, by a person who is signed in to tret in an
ordinary browser session (cookie). Linking is a two-step bind done entirely
server-side between a signed-in tret caller and a fresh Entra sign-in. The two
link endpoints accept any ordinary `current_user` caller (a cookie session, or
an OIDC bearer token when that is enabled) and refuse only a Teams session:

1. `POST /link/start` returns an Entra authorize URL carrying a
   random nonce and a signed `state` that binds the nonce hash to this user and
   credential version. The popup the tab opens goes to that URL; the person
   signs in to Microsoft there, and Entra returns an ID token in the URL
   fragment of tret's own `/teams/link` page.
2. `POST /link` (the same signed-in caller) receives that ID token and `state`.
   The ID token proves control of the Microsoft account (signature, issuer tied
   to `tid`, `aud` = this app, nonce = the one in `state`); the signed-in
   caller proves the tret account; the signed `state` ties the two to the same attempt.

No secret is handed to the Teams host, so a different Teams app that gets to
open the popup learns nothing it can redeem. A Teams session token is rejected
by both link endpoints, so a Teams session cannot attach another Microsoft
account.

**The Teams session token** is a signed, time-limited token bound to the
user's credential version (password change / session revocation ends it) and to
the `external_identities` row it was minted for (unlinking ends it at once). The
row itself records the credential version at link time: if that no longer
matches when the person next signs in from Teams, the row is deleted and they
must link again. A request authenticated by a Teams token is never given a
cookie (`auth._issue_session`) and ignores any cookie it also carries
(`auth._session_payload`). Other than the link endpoints, nothing here limits
what a Teams session may do in the API: it is a full session for that user.

**Rate limiting.** There is deliberately no per-address limiter on these
endpoints: behind a reverse proxy every client shares one socket peer, so a
bucket keyed on it would let anyone lock every user out with junk tokens, and
a signature check is cheap. What is bounded instead: input sizes (422 on
oversize fields) and the JWKS refetch an unknown `kid` provokes (at most one
per minute per process).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlencode, urlsplit

from authlib.jose import JsonWebKey, JsonWebToken
from authlib.jose.errors import JoseError
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from itsdangerous import BadSignature, URLSafeTimedSerializer
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError

from tret.api.auth import credential_version, current_user
from tret.config import Settings, get_settings
from tret.db.engine import get_db
from tret.db.models import ExternalIdentity, TeamsConversation, User

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth/teams", tags=["auth"])

# Entra's `common` endpoint serves the signing keys for every tenant (and the
# personal-account issuer); one URL covers a multi-tenant registration. It is
# fetched through `api/oidc.py::_jwks`, whose `_get_json` already builds a
# one-host egress allowlist for whatever URL it is handed -- the same path the
# OIDC login uses for its own IdP, so no per-class `TRET_EGRESS_*` switch gates
# it. It is not exempt from the master switch, though: with `TRET_EGRESS=off`
# the fetch is refused and every Teams endpoint that verifies a token answers
# 503 (see `_fetch_jwks`).
ENTRA_JWKS_URL = "https://login.microsoftonline.com/common/discovery/v2.0/keys"
ENTRA_AUTHORIZE_URL = "https://login.microsoftonline.com/{authority}/oauth2/v2.0/authorize"
PROVIDER = "entra"

TEAMS_SESSION_PREFIX = "tts_"
TEAMS_SESSION_MAX_AGE = 3600  # one hour; the tab re-exchanges a fresh Teams token when it lapses
LINK_STATE_MAX_AGE = 600  # ten minutes to finish the Microsoft sign-in popup
# At most one JWKS refetch per this many seconds, process-wide, no matter how
# many unknown-`kid` tokens arrive (see `_signing_keys_for`).
JWKS_REFETCH_MIN_INTERVAL = 60.0

# The Microsoft client applications Teams SSO tokens are issued to: Teams
# (desktop/mobile, web), Microsoft 365 (web, desktop, mobile / Outlook desktop)
# and Outlook (web, mobile). A token's `azp` (v2) / `appid` (v1) must be one of
# these or one of `settings.teams_extra_client_ids`.
KNOWN_CLIENT_IDS = frozenset(
    {
        "1fec8e78-bce4-4aaf-ab1b-5451cc387264",  # Teams desktop / mobile
        "5e3ce6c0-2b1f-4285-8d4b-75ee78787346",  # Teams web
        "4765445b-32c6-49b0-83e6-1d93765276ca",  # Microsoft 365 web
        "0ec893e0-5785-4de6-99da-4ed124e5296c",  # Microsoft 365 desktop
        "d3590ed6-52b3-4102-aeff-aad2292ab01c",  # Microsoft 365 mobile / Outlook desktop
        "bc59ab01-8403-45c6-8796-ac3ef710b3e3",  # Outlook web
        "27922004-5251-4030-b22d-91ecd9a37ea4",  # Outlook mobile
    }
)

_GUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_VERIFY_FAILED = "Could not verify the Teams token"
_ID_VERIFY_FAILED = "Could not verify the Microsoft sign-in"
_BAD_LINK_REQUEST = "This link request is invalid or has expired"
_LINK_RACE = "Could not link this Microsoft account. Try again."
_ALREADY_LINKED = "This Microsoft account is already linked to another tret account"

# Monotonic time of the last unknown-kid JWKS refetch; see `_signing_keys_for`.
_last_jwks_refetch = float("-inf")
# After a failed JWKS fetch, further fetches are refused until this monotonic
# time; see `_fetch_jwks`. Kept here, not in oidc.py, so other callers of
# `oidc._jwks` behave exactly as before.
_jwks_failed_until = float("-inf")
JWKS_FAILURE_BACKOFF = 30.0
_UNREACHABLE = "Teams sign-in is unavailable: the server could not reach Microsoft"

# Field caps: an Entra token is a few KB, so anything larger is not one.
MAX_TOKEN_CHARS = 16384
MAX_STATE_CHARS = 4096


def teams_enabled(settings: Settings) -> bool:
    """Whether Teams sign-in is on at all. A single, empty-by-default switch --
    see this module's docstring."""
    return bool(settings.teams_client_id.strip())


def teams_bot_enabled(settings: Settings) -> bool:
    """Whether the Teams bot (notifications and approval cards, `tret/teams/`)
    is on: the bot secret, the tab's client id and the public app URL must ALL be
    set. Any one empty and there is no `/api/teams/messages` route, no outbound
    call to Teams and no notification sink."""
    if not (settings.teams_bot_secret.strip() and settings.teams_client_id.strip()):
        return False
    # The cards link to this URL, so it must be https. A localhost URL (including
    # the built-in default) is accepted only with the explicit development opt-in.
    url = settings.app_url.strip()
    if url.lower().startswith("https://"):
        return True
    host = urlsplit(url).hostname
    return settings.teams_bot_allow_local and host in ("localhost", "127.0.0.1", "::1")


def teams_chat_enabled(settings: Settings) -> bool:
    """The conversational bot: needs the bot itself and `TRET_TEAMS_BOT_CHAT`."""
    return settings.teams_bot_chat and teams_bot_enabled(settings)


def teams_message_action_enabled(settings: Settings) -> bool:
    """The "Send to tret" message action: needs the chat bot and its own switch."""
    return settings.teams_bot_message_action and teams_chat_enabled(settings)


def bot_app_id(settings: Settings) -> str:
    """The bot's Entra application id: its own setting, else the tab's."""
    return (settings.teams_bot_app_id.strip() or settings.teams_client_id.strip()).lower()


@dataclass(frozen=True)
class EntraIdentity:
    tenant_id: str
    object_id: str
    # Display only (settings screen). Never used to match or authorize.
    label: str | None


# ── Entra token verification ─────────────────────────────────────────────────
def _fail(reason: str, message: str = _VERIFY_FAILED) -> HTTPException:
    """One public message per verifier for every failure (no oracle for which
    check failed); the reason goes to the log, never the token."""
    log.info("entra token rejected: %s", reason)
    return HTTPException(401, message)


def _header_kid(token: str) -> str | None:
    try:
        segment = token.split(".", 1)[0]
        header = json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))
    except Exception:  # noqa: BLE001 -- includes RecursionError from a deeply nested header
        return None
    kid = header.get("kid") if isinstance(header, dict) else None
    return kid if isinstance(kid, str) and kid else None


def _has_key(jwks: dict, kid: str) -> bool:
    keys = jwks.get("keys") if isinstance(jwks, dict) else None
    return isinstance(keys, list) and any(isinstance(k, dict) and k.get("kid") == kid for k in keys)


async def _fetch_jwks() -> dict:
    """`oidc._jwks` for the Entra keys, with Teams-specific failure handling.

    A failed fetch (egress off, Microsoft unreachable, bad status) becomes a
    503 with a Teams message instead of `oidc._get_json`'s "OIDC login is
    unavailable" text, and is remembered for `JWKS_FAILURE_BACKOFF` seconds:
    the endpoints that reach this are unauthenticated, and each attempt can
    block for the 15 s outbound timeout, so without the memory anonymous
    requests could each pin a worker while Microsoft is down. Only consulted
    when the keys are not already cached, so a warm cache keeps serving."""
    global _jwks_failed_until
    from tret.api import oidc

    cached = oidc._jwks_cache.get(ENTRA_JWKS_URL)
    fresh = cached is not None and time.monotonic() - cached[0] < oidc._CACHE_TTL_SECONDS
    if not fresh and time.monotonic() < _jwks_failed_until:
        raise HTTPException(503, _UNREACHABLE)
    try:
        return await oidc._jwks(ENTRA_JWKS_URL)
    except HTTPException as exc:
        _jwks_failed_until = time.monotonic() + JWKS_FAILURE_BACKOFF
        log.warning("could not fetch the Entra signing keys: %s", exc.detail)
        raise HTTPException(503, _UNREACHABLE) from exc


async def _signing_keys_for(kid: str) -> dict:
    """The cached Entra JWKS, refetched if it has no key for `kid` (Entra
    rotates signing keys; a token signed by a new key must not fail for up to
    the cache TTL). The refetch is capped at one per `JWKS_REFETCH_MIN_INTERVAL`
    process-wide: this runs before any authentication, so without a cap an
    anonymous caller could make the server fetch from Microsoft on every
    request just by sending random `kid`s.

    Trade-off, accepted: because the cap is process-wide and spent by any
    unknown `kid`, one junk request can delay picking up a genuine key rotation
    by up to `JWKS_REFETCH_MIN_INTERVAL` (tokens signed by the new key get a
    401 until then; the tab simply retries)."""
    global _last_jwks_refetch
    # Lazy, like oidc_bearer.py: oidc.py imports api/auth.py.
    from tret.api import oidc

    jwks = await _fetch_jwks()
    if not _has_key(jwks, kid):
        now = time.monotonic()
        if now - _last_jwks_refetch >= JWKS_REFETCH_MIN_INTERVAL:
            _last_jwks_refetch = now
            previous = oidc._jwks_cache.pop(ENTRA_JWKS_URL, None)
            try:
                jwks = await _fetch_jwks()
            except HTTPException:
                # Keep serving the keys we had; this token just fails as unknown.
                if previous is None:
                    raise
                oidc._jwks_cache[ENTRA_JWKS_URL] = previous
                jwks = previous[1]
    return jwks


async def _verify_entra_jwt(
    token: str,
    settings: Settings,
    *,
    essential: tuple[str, ...],
    issuer_templates: tuple[str, ...],
    message: str,
) -> tuple[dict, EntraIdentity]:
    """What an access token and an ID token have in common: signature against
    the Entra JWKS (RS256 only), the standard claims, `tid`/`oid` shape, the
    issuer tied to the token's own `tid`, the tenant allowlist and the display
    label. Audience, scope/client and nonce checks are the callers'."""
    kid = _header_kid(token)
    if kid is None:
        raise _fail("no kid in the token header", message)
    jwks = await _signing_keys_for(kid)
    try:
        key_set = JsonWebKey.import_key_set(jwks)
        # RS256 only: authlib rejects any other header `alg` (HS*, `none`, ...)
        # before it looks at a key, which is the algorithm-confusion defence.
        claims = JsonWebToken(["RS256"]).decode(
            token,
            key_set,
            claims_options={name: {"essential": True} for name in essential},
        )
        claims.validate(leeway=30)  # exp / nbf, plus the essential claims above
    except (JoseError, KeyError, ValueError, TypeError, RecursionError) as exc:
        raise _fail(f"signature or standard claims ({type(exc).__name__})", message) from exc

    tid, oid = claims.get("tid"), claims.get("oid")
    if not (isinstance(tid, str) and _GUID_RE.fullmatch(tid)):
        raise _fail("tid is not a GUID", message)
    if not (isinstance(oid, str) and _GUID_RE.fullmatch(oid)):
        raise _fail("oid is not a GUID", message)

    # The issuer is tied to this token's own tenant: the keys are shared, so
    # without this a token minted in an attacker's tenant would verify.
    if claims.get("iss") not in tuple(t.format(tid=tid) for t in issuer_templates):
        raise _fail("iss does not match tid", message)

    if settings.teams_allowed_tenants and tid.lower() not in settings.teams_allowed_tenants:
        raise _fail("tenant not allowed", message)

    label = next(
        (
            str(claims[name])[:200]
            for name in ("preferred_username", "upn", "name")
            if isinstance(claims.get(name), str) and claims[name]
        ),
        None,
    )
    return dict(claims), EntraIdentity(tenant_id=tid.lower(), object_id=oid.lower(), label=label)


_V2_ISSUER = "https://login.microsoftonline.com/{tid}/v2.0"
_V1_ISSUER = "https://sts.windows.net/{tid}/"


async def verify_entra_token(token: str, settings: Settings) -> EntraIdentity:
    """Verify an Entra access token from Teams SSO, or raise `HTTPException(401)`.
    See the module docstring for the multi-tenant issuer reasoning."""
    claims, identity = await _verify_entra_jwt(
        token,
        settings,
        essential=("exp", "iss", "aud", "tid", "oid"),
        issuer_templates=(_V2_ISSUER, _V1_ISSUER),
        message=_VERIFY_FAILED,
    )
    audiences = {settings.teams_client_id.strip()}
    if settings.teams_app_id_uri.strip():
        audiences.add(settings.teams_app_id_uri.strip())
    aud = claims.get("aud")
    token_audiences = [aud] if isinstance(aud, str) else aud if isinstance(aud, list) else []
    if not any(isinstance(a, str) and a in audiences for a in token_audiences):
        raise _fail("aud is not this app")

    # The client application that asked for the token: `azp` on a v2 token,
    # `appid` on a v1 token (the issuer already told us which this is).
    client_claim = "azp" if str(claims.get("iss", "")).startswith("https://login.") else "appid"
    client = claims.get(client_claim)
    allowed = KNOWN_CLIENT_IDS | set(settings.teams_extra_client_ids or [])
    if not (isinstance(client, str) and client.lower() in allowed):
        raise _fail(f"{client_claim} is not a known client application")

    scp = claims.get("scp")
    if not (isinstance(scp, str) and settings.teams_scope in scp.split()):
        raise _fail("missing scope")
    return identity


async def verify_entra_id_token(
    id_token: str, settings: Settings, *, nonce_hash: str
) -> EntraIdentity:
    """Verify the ID token the link popup got back from Entra (implicit flow),
    or raise `HTTPException(401)`. `aud` is exactly this app's client id, the
    issuer is the v2 one for the token's `tid`, and the `nonce` claim must hash
    to the value the signed `state` committed to when the sign-in was started."""
    claims, identity = await _verify_entra_jwt(
        id_token,
        settings,
        essential=("exp", "iss", "aud", "tid", "oid", "nonce"),
        issuer_templates=(_V2_ISSUER,),
        message=_ID_VERIFY_FAILED,
    )
    if claims.get("aud") != settings.teams_client_id.strip():
        raise _fail("aud is not this app", _ID_VERIFY_FAILED)
    nonce = claims.get("nonce")
    if not isinstance(nonce, str) or not hmac.compare_digest(
        hashlib.sha256(nonce.encode()).hexdigest(), nonce_hash
    ):
        raise _fail("nonce mismatch", _ID_VERIFY_FAILED)
    return identity


# ── tret's own Teams session token ───────────────────────────────────────────
def _session_serializer(settings: Settings) -> URLSafeTimedSerializer:
    # A salt of its own: this token must never be accepted where a cookie
    # session is expected, nor the reverse.
    return URLSafeTimedSerializer(settings.secret_key, salt="tret-teams-session")


def _link_serializer(settings: Settings) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(settings.secret_key, salt="tret-teams-link")


def issue_teams_session(user: User, identity: ExternalIdentity) -> str:
    payload = {"uid": str(user.id), "cv": credential_version(user), "eid": str(identity.id)}
    return TEAMS_SESSION_PREFIX + _session_serializer(get_settings()).dumps(payload)


async def authenticate_teams_session(
    request: Request, credential: str, db: AsyncSession, settings: Settings
) -> User:
    """Resolve a `tts_` bearer credential to its active `User`, or 401.

    Called from `api/auth.py::current_user` only when Teams is enabled and an
    `Authorization: Bearer tts_...` header was actually presented. Re-checks
    on every request: the user still exists and is enabled, the credential
    version still matches (password change / "revoke sessions"), and the
    identity row the token was minted for still exists and still belongs to
    that user -- so unlinking revokes outstanding tokens immediately.
    """
    invalid = HTTPException(401, "Invalid session")
    try:
        payload = _session_serializer(settings).loads(
            credential.removeprefix(TEAMS_SESSION_PREFIX), max_age=TEAMS_SESSION_MAX_AGE
        )
        user_id = uuid.UUID(payload["uid"])
        identity_id = uuid.UUID(payload["eid"])
        cv = payload["cv"]
    except (BadSignature, KeyError, ValueError, TypeError, AttributeError):
        raise invalid from None
    user = await db.get(User, user_id)
    if user is None or user.disabled or cv != credential_version(user):
        raise invalid
    identity = await db.get(ExternalIdentity, identity_id)
    if identity is None or identity.user_id != user.id:
        raise invalid
    request.state.auth_via = "teams"
    return user


def _refuse_teams_session(request: Request) -> None:
    if getattr(request.state, "auth_via", None) == "teams":
        raise HTTPException(403, "Sign in to tret directly to link a Microsoft account")


# ── endpoints ────────────────────────────────────────────────────────────────
class TeamsTokenIn(BaseModel):
    token: str = Field(max_length=MAX_TOKEN_CHARS)


class TeamsLinkStartIn(BaseModel):
    login_hint: str | None = Field(default=None, max_length=320)
    # The Microsoft account the Teams tab is signed in as. When given, `/link`
    # binds only that account; both or neither (a page opened outside Teams has
    # neither).
    expected_tenant_id: str | None = Field(default=None, max_length=64)
    expected_object_id: str | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def _expected_account(self):
        pair = (self.expected_tenant_id, self.expected_object_id)
        if (pair[0] is None) != (pair[1] is None):
            raise ValueError("expected_tenant_id and expected_object_id go together")
        if pair[0] is not None:
            for value in pair:
                if not _GUID_RE.fullmatch(value):
                    raise ValueError("expected_tenant_id and expected_object_id must be GUIDs")
            self.expected_tenant_id = pair[0].lower()
            self.expected_object_id = pair[1].lower()
        return self


class TeamsLinkIn(BaseModel):
    id_token: str = Field(max_length=MAX_TOKEN_CHARS)
    state: str = Field(max_length=MAX_STATE_CHARS)


class TeamsSessionOut(BaseModel):
    session_token: str
    expires_in: int


class TeamsLinkStartOut(BaseModel):
    authorize_url: str
    state: str


class TeamsLinkedOut(BaseModel):
    linked: bool
    tenant_id: str
    label: str | None = None


class TeamsLinkOut(BaseModel):
    linked: bool
    tenant_id: str | None = None
    label: str | None = None
    linked_at: datetime | None = None


async def _find_identity(
    db: AsyncSession, tenant_id: str, subject: str
) -> ExternalIdentity | None:
    return (
        await db.execute(
            select(ExternalIdentity).where(
                ExternalIdentity.provider == PROVIDER,
                ExternalIdentity.tenant_id == tenant_id,
                ExternalIdentity.subject == subject,
            )
        )
    ).scalar_one_or_none()


async def _user_identity(db: AsyncSession, user: User) -> ExternalIdentity | None:
    return (
        await db.execute(
            select(ExternalIdentity).where(
                ExternalIdentity.user_id == user.id, ExternalIdentity.provider == PROVIDER
            )
        )
    ).scalar_one_or_none()


@router.post("/session", response_model=TeamsSessionOut)
async def exchange_session(
    body: TeamsTokenIn, db: AsyncSession = Depends(get_db)
) -> TeamsSessionOut:
    """Trade a verified Teams SSO token for a tret session token. Never
    creates a user; sets no cookie (the tab cannot rely on one)."""
    settings = get_settings()
    entra = await verify_entra_token(body.token, settings)
    identity = await _find_identity(db, entra.tenant_id, entra.object_id)
    not_linked = HTTPException(
        403,
        detail={
            "code": "teams_not_linked",
            "message": "This Microsoft account is not linked to a tret account yet.",
        },
    )
    if identity is None:
        raise not_linked
    user = await db.get(User, identity.user_id)
    if user is None or user.disabled:
        raise HTTPException(401, "Account deactivated")
    if identity.linked_cv != credential_version(user):
        # The password changed or sessions were revoked since this Microsoft
        # account was linked: that is the account owner saying "sign everything
        # out", and a link made under the old credential must not survive it.
        log.info(
            "teams identity expired by credential change: user=%s tenant=%s object=%s",
            user.id, identity.tenant_id, identity.subject,
        )
        await db.delete(identity)
        await db.commit()
        raise not_linked
    return TeamsSessionOut(
        session_token=issue_teams_session(user, identity), expires_in=TEAMS_SESSION_MAX_AGE
    )


def _link_redirect_base(settings: Settings) -> str:
    """tret's public base URL, for the redirect URI registered in the Entra app
    (`<app_url>/teams/link`). https only, except a localhost development
    server, because Entra refuses a plain-http redirect elsewhere and a
    missing value would send the sign-in to the wrong place."""
    base = settings.app_url.strip().rstrip("/")
    parts = urlsplit(base)
    local = parts.hostname in ("localhost", "127.0.0.1", "::1")
    if not parts.hostname or parts.scheme not in ("https", "http") or (
        parts.scheme == "http" and not local
    ):
        raise HTTPException(
            400,
            "TRET_APP_URL must be set to this deployment's public https URL "
            "before a Microsoft account can be linked for Teams.",
        )
    return base


@router.post("/link/start", response_model=TeamsLinkStartOut)
async def link_start(
    body: TeamsLinkStartIn, request: Request, user: User = Depends(current_user)
) -> TeamsLinkStartOut:
    """Begin linking: returns the Entra sign-in URL for the popup and the
    signed `state` the finishing call must present. Any signed-in caller
    except a Teams session."""
    _refuse_teams_session(request)
    settings = get_settings()
    redirect_base = _link_redirect_base(settings)
    nonce = secrets.token_urlsafe(32)
    state = _link_serializer(settings).dumps(
        {
            "uid": str(user.id),
            "cv": credential_version(user),
            "nh": hashlib.sha256(nonce.encode()).hexdigest(),
            # Present only when the tab said which Microsoft account it is.
            "et": body.expected_tenant_id,
            "eo": body.expected_object_id,
        }
    )
    tenants = settings.teams_allowed_tenants or []
    authority = tenants[0] if len(tenants) == 1 else "organizations"
    params = {
        "client_id": settings.teams_client_id.strip(),
        "response_type": "id_token",
        "response_mode": "fragment",
        "redirect_uri": f"{redirect_base}/teams/link",
        "scope": "openid profile",
        "nonce": nonce,
        "state": state,
        "prompt": "select_account",
    }
    if body.login_hint:
        params["login_hint"] = body.login_hint
    return TeamsLinkStartOut(
        authorize_url=ENTRA_AUTHORIZE_URL.format(authority=authority) + "?" + urlencode(params),
        state=state,
    )


@router.post("/link", response_model=TeamsLinkedOut)
async def link_identity(
    body: TeamsLinkIn,
    request: Request,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> TeamsLinkedOut:
    """Finish linking: bind the Microsoft account the ID token proves to the
    signed-in tret user the `state` was minted for. Any signed-in caller except a
    Teams session. Returns
    no session token; the tab runs the normal `/session` exchange afterwards."""
    _refuse_teams_session(request)
    settings = get_settings()
    bad_request = HTTPException(400, _BAD_LINK_REQUEST)
    try:
        state = _link_serializer(settings).loads(body.state, max_age=LINK_STATE_MAX_AGE)
        state_uid, state_cv, nonce_hash = state["uid"], state["cv"], state["nh"]
        if not all(isinstance(v, str) for v in (state_uid, state_cv, nonce_hash)):
            raise TypeError
    except (BadSignature, KeyError, ValueError, TypeError, AttributeError):
        raise bad_request from None
    # The attempt must belong to the account holding this cookie, at the
    # credential version it started under.
    if state_uid != str(user.id) or state_cv != credential_version(user):
        raise bad_request

    entra = await verify_entra_id_token(body.id_token, settings, nonce_hash=nonce_hash)
    cv = credential_version(user)

    # If the tab told us which Microsoft account it is signed in as, bind only
    # that one: the popup lets the person pick any account, and a wrong pick
    # must not replace a correct earlier link or leave the wrong one linked.
    expected = (state.get("et"), state.get("eo"))
    if any(expected) and expected != (entra.tenant_id, entra.object_id):
        raise HTTPException(
            400,
            detail={
                "code": "teams_wrong_account",
                "message": "That Microsoft account is different from the one signed in to Teams. "
                "Pick the same account and try again.",
            },
        )

    # One try around every write: two concurrent links (or a double-click) can
    # collide on either unique constraint or find a row already gone.
    try:
        existing = await _find_identity(db, entra.tenant_id, entra.object_id)
        if existing is not None:
            if existing.user_id != user.id:
                raise HTTPException(409, _ALREADY_LINKED)
            existing.linked_cv = cv  # idempotent; the person just re-proved control
            existing.label = entra.label or existing.label
            await db.commit()
        else:
            previous = await _user_identity(db, user)
            if previous is not None:
                await db.delete(previous)
                await db.flush()  # free the (user, provider) slot before the insert
            db.add(
                ExternalIdentity(
                    user_id=user.id,
                    provider=PROVIDER,
                    tenant_id=entra.tenant_id,
                    subject=entra.object_id,
                    label=entra.label,
                    linked_cv=cv,
                )
            )
            await db.flush()
            await db.commit()
            log.info(
                "teams identity %s: user=%s tenant=%s object=%s",
                "relinked" if previous is not None else "linked",
                user.id, entra.tenant_id, entra.object_id,
            )
    except (IntegrityError, StaleDataError):
        await db.rollback()
        raise HTTPException(409, _LINK_RACE) from None
    return TeamsLinkedOut(linked=True, tenant_id=entra.tenant_id, label=entra.label)


@router.get("/link", response_model=TeamsLinkOut)
async def link_status(
    user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> TeamsLinkOut:
    identity = await _user_identity(db, user)
    if identity is None:
        return TeamsLinkOut(linked=False)
    return TeamsLinkOut(
        linked=True,
        tenant_id=identity.tenant_id,
        label=identity.label,
        linked_at=identity.created_at,
    )


@router.delete("/link", status_code=204)
async def unlink_identity(
    user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> Response:
    identity = await _user_identity(db, user)
    if identity is not None:
        await db.delete(identity)
        await db.commit()
        log.info(
            "teams identity unlinked: user=%s tenant=%s object=%s",
            user.id, identity.tenant_id, identity.subject,
        )
    return Response(status_code=204)


# ── notification preferences (the Teams bot; tret/teams/) ─────────────────────
class NotifyPrefsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approvals: bool | None = None
    batch_finished: bool | None = None
    run_finished: bool | None = None


class NotifyPrefsValues(BaseModel):
    approvals: bool
    batch_finished: bool
    run_finished: bool


class NotifyPrefsOut(BaseModel):
    bot_enabled: bool
    installed: bool
    prefs: NotifyPrefsValues


async def _prefs_out(db: AsyncSession, identity: ExternalIdentity) -> NotifyPrefsOut:
    from tret.teams.prefs import effective_prefs

    conv = (
        await db.execute(
            select(TeamsConversation).where(
                TeamsConversation.tenant_id == identity.tenant_id,
                TeamsConversation.user_object_id == identity.subject,
                TeamsConversation.conversation_type == "personal",
            )
        )
    ).scalar_one_or_none()
    return NotifyPrefsOut(
        bot_enabled=teams_bot_enabled(get_settings()),
        installed=bool(conv is not None and conv.installed),
        prefs=NotifyPrefsValues(**effective_prefs(identity)),
    )


async def _linked_identity(db: AsyncSession, user: User) -> ExternalIdentity:
    identity = await _user_identity(db, user)
    if identity is None:
        raise HTTPException(
            404,
            detail={
                "code": "teams_not_linked",
                "message": "This tret account is not linked to a Microsoft account.",
            },
        )
    return identity


@router.get("/notifications", response_model=NotifyPrefsOut)
async def get_notifications(
    user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> NotifyPrefsOut:
    return await _prefs_out(db, await _linked_identity(db, user))


@router.put("/notifications", response_model=NotifyPrefsOut)
async def put_notifications(
    body: NotifyPrefsIn, user: User = Depends(current_user), db: AsyncSession = Depends(get_db)
) -> NotifyPrefsOut:
    from tret.teams.prefs import effective_prefs

    identity = await _linked_identity(db, user)
    merged = {**effective_prefs(identity), **body.model_dump(exclude_none=True)}
    identity.notify_prefs = merged
    await db.commit()
    return await _prefs_out(db, identity)
