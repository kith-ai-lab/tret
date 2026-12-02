"""Bot Framework connector: verify what Microsoft sends us, and send cards back.

Inbound (`verify_bot_request`): every check is mandatory. RS256 only; signature
against the Bot Framework JWKS; `iss`, `aud`, `exp`/`nbf`; the token's
`serviceurl` claim must equal the activity's `serviceUrl`; the signing key's
`endorsements` must list the activity's `channelId`, which must be `msteams`;
and `serviceUrl` itself must be https on a host in `TRET_TEAMS_BOT_SERVICE_HOSTS`.

Outbound: a client-credentials token (cached, one request at a time) and
`send_activity` / `update_activity`. Every call goes through `tret.net.build_client`
with a one-host policy, and the service URL is re-checked against the allowlist
immediately before the bearer token is attached.
"""
from __future__ import annotations

import asyncio
import logging
import time
import weakref
from urllib.parse import quote, urlsplit

import httpx
from authlib.jose import JsonWebKey, JsonWebToken
from authlib.jose.errors import JoseError
from fastapi import HTTPException

from tret.config import Settings, get_settings
from tret.net import EgressDenied, build_client
from tret.net.policy import MODE_OFF, MODE_ON, VERIFY_NONE, ClassPolicy

log = logging.getLogger(__name__)

BOT_JWKS_URL = "https://login.botframework.com/v1/.well-known/keys"
BOT_ISSUER = "https://api.botframework.com"
BOT_SCOPE = "https://api.botframework.com/.default"
TOKEN_URL = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
EGRESS_LABEL = "teams"  # audit-log label only, like oidc's

JWKS_TTL = 24 * 3600.0
JWKS_REFETCH_MIN_INTERVAL = 60.0
JWKS_FAILURE_BACKOFF = 30.0
LEEWAY = 300
SEND_TIMEOUT = 10.0
MAX_ATTEMPTS = 3
MAX_RETRY_AFTER = 10.0

_keys: dict | None = None
_keys_at = float("-inf")
_last_refetch = float("-inf")
_failed_until = float("-inf")
_UNREACHABLE = "Could not reach the Bot Framework signing keys"

_token_cache: dict = {}  # {"key": (app, tenant), "token": str, "expires": monotonic}
_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = weakref.WeakKeyDictionary()
_fetch_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = weakref.WeakKeyDictionary()


def reset_state() -> None:
    """Tests only."""
    global _keys, _keys_at, _last_refetch, _failed_until
    _keys, _keys_at, _last_refetch, _failed_until = None, float("-inf"), float("-inf"), float("-inf")
    _token_cache.clear()


class ConnectorError(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(f"{code} ({status})")
        self.status = status
        self.code = code

    @property
    def blocked(self) -> bool:
        """The person removed the app or blocked the bot (403 MessageWritesBlocked, or 404)."""
        return self.code in ("message_writes_blocked", "not_found")


# ── service URL allowlist ────────────────────────────────────────────────────
def service_url_allowed(url: object, settings: Settings) -> bool:
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and not parts.username
        and not parts.password
        and port in (None, 443)
        and bool(host)
        and host in (settings.teams_bot_service_hosts or [])
    )


def _norm_url(url: str) -> str:
    return url[:-1] if url.endswith("/") else url


# ── inbound verification ─────────────────────────────────────────────────────
async def _fetch_keys() -> dict:
    global _keys, _keys_at, _failed_until
    from tret.api import oidc

    if time.monotonic() < _failed_until:
        raise HTTPException(503, _UNREACHABLE)
    try:
        jwks = await oidc._get_json(BOT_JWKS_URL)
        if not isinstance(jwks, dict) or not isinstance(jwks.get("keys"), list):
            raise HTTPException(502, "bad key document")
    except (HTTPException, ValueError) as exc:  # ValueError: a 200 whose body is not JSON
        _failed_until = time.monotonic() + JWKS_FAILURE_BACKOFF
        log.warning(
            "could not fetch the Bot Framework signing keys: %s",
            exc.detail if isinstance(exc, HTTPException) else "unreadable response",
        )
        raise HTTPException(503, _UNREACHABLE) from exc
    _keys, _keys_at = jwks, time.monotonic()
    return jwks


def _find_key(jwks: dict, kid: str) -> dict | None:
    return next((k for k in jwks.get("keys", []) if isinstance(k, dict) and k.get("kid") == kid), None)


async def _keys_for(kid: str) -> dict:
    global _last_refetch, _keys, _keys_at

    def fresh() -> bool:
        return _keys is not None and time.monotonic() - _keys_at < JWKS_TTL

    # One fetch in flight: a cold cache under concurrent requests makes one request.
    if not fresh():
        async with _loop_lock(_fetch_locks):
            if not fresh():
                await _fetch_keys()
    jwks = _keys
    if _find_key(jwks, kid) is None:
        async with _loop_lock(_fetch_locks):
            jwks = _keys
            if _find_key(jwks, kid) is None and time.monotonic() - _last_refetch >= JWKS_REFETCH_MIN_INTERVAL:
                _last_refetch = time.monotonic()
                previous = (_keys, _keys_at)
                try:
                    jwks = await _fetch_keys()
                except HTTPException:
                    _keys, _keys_at = previous  # keep serving what we had; this token fails as unknown
                    jwks = _keys
    return jwks


def _deny(reason: str, status: int = 401) -> HTTPException:
    log.info("bot request rejected: %s", reason)
    return HTTPException(status, "Not authorized")


async def verify_bot_request(authorization_header: str | None, activity: dict, settings: Settings) -> None:
    from tret.api.teams_auth import _header_kid, bot_app_id

    scheme, _, token = (authorization_header or "").partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        raise _deny("no bearer token")
    kid = _header_kid(token)
    if kid is None:
        raise _deny("no kid")
    jwks = await _keys_for(kid)
    key = _find_key(jwks, kid)
    if key is None:
        raise _deny("unknown kid")
    try:
        claims = JsonWebToken(["RS256"]).decode(
            token,
            JsonWebKey.import_key_set(jwks),
            claims_options={n: {"essential": True} for n in ("iss", "aud", "exp")},
        )
        claims.validate(leeway=LEEWAY)
    except (JoseError, KeyError, ValueError, TypeError, RecursionError) as exc:
        raise _deny(f"signature or standard claims ({type(exc).__name__})") from exc
    if claims.get("iss") != BOT_ISSUER:
        raise _deny("iss")
    aud = claims.get("aud")
    auds = [aud] if isinstance(aud, str) else aud if isinstance(aud, list) else []
    if bot_app_id(settings) not in {a.lower() for a in auds if isinstance(a, str)}:
        raise _deny("aud")

    activity_url = activity.get("serviceUrl")
    claim_url = next(
        (v for k, v in claims.items() if isinstance(k, str) and k.lower() == "serviceurl"), None
    )
    if not (
        isinstance(activity_url, str)
        and isinstance(claim_url, str)
        and _norm_url(claim_url) == _norm_url(activity_url)
    ):
        raise _deny("serviceurl claim does not match the activity", 403)
    channel = activity.get("channelId")
    endorsements = key.get("endorsements")
    if channel != "msteams" or not (isinstance(endorsements, list) and channel in endorsements):
        raise _deny("channel not endorsed", 403)
    if not service_url_allowed(activity_url, settings):
        raise _deny("serviceUrl host is not allowed", 403)


# ── outbound ─────────────────────────────────────────────────────────────────
def _policy(url: str) -> ClassPolicy:
    host = (urlsplit(url).hostname or "").lower()
    from tret.config import get_settings as _gs

    return ClassPolicy(
        name=EGRESS_LABEL,
        mode=MODE_OFF if _gs().egress.strip().lower() == "off" else MODE_ON,
        allow_hosts=frozenset({host}) if host else frozenset(),
        allow_http=False,
        standard_ports_only=True,
        # An operator-named destination (config), like the OIDC issuer.
        verify_addresses=VERIFY_NONE,
        max_bytes=0,
        timeout_seconds=SEND_TIMEOUT,
    )


async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


async def _http(method: str, url: str, **kw) -> httpx.Response:
    try:
        async with build_client(EGRESS_LABEL, policy=_policy(url), timeout=SEND_TIMEOUT) as client:
            return await client.request(method, url, **kw)
    except EgressDenied as exc:
        raise ConnectorError(0, "egress_denied") from exc
    except httpx.HTTPError as exc:
        raise ConnectorError(0, "unreachable") from exc


def _loop_lock(registry) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = registry.get(loop)
    if lock is None:
        lock = registry[loop] = asyncio.Lock()
    return lock


def _lock() -> asyncio.Lock:
    return _loop_lock(_locks)


async def bot_token(settings: Settings | None = None, *, rejected: str | None = None) -> str:
    """The cached bot token. `rejected` is a token the service just refused (401):
    a cached token different from it is already a fresh one (another sender
    refreshed first), so concurrent senders share one refresh."""
    from tret.api.teams_auth import bot_app_id

    settings = settings or get_settings()
    key = (bot_app_id(settings), settings.teams_bot_tenant_id or "botframework.com")
    async with _lock():
        if (
            _token_cache.get("key") == key
            and time.monotonic() < _token_cache.get("expires", 0.0)
            and _token_cache.get("token") != rejected
        ):
            return _token_cache["token"]
        response = await _http(
            "POST",
            TOKEN_URL.format(tenant=key[1]),
            data={
                "grant_type": "client_credentials",
                "client_id": key[0],
                "client_secret": settings.teams_bot_secret,
                "scope": BOT_SCOPE,
            },
        )
        try:
            body = response.json()
            token, ttl = body["access_token"], float(body.get("expires_in", 3600))
        except (ValueError, KeyError, TypeError) as exc:
            raise ConnectorError(response.status_code, "token_failed") from exc
        if response.status_code != 200 or not isinstance(token, str):
            raise ConnectorError(response.status_code, "token_failed")
        _token_cache.update(key=key, token=token, expires=time.monotonic() + max(ttl - 300, 0))
        return token


def _error_for(response: httpx.Response) -> ConnectorError:
    status = response.status_code
    if status == 404:
        return ConnectorError(status, "not_found")
    if status == 403 and "MessageWritesBlocked" in (response.text or "")[:2000]:
        return ConnectorError(status, "message_writes_blocked")
    return ConnectorError(status, f"http_{status}")


async def _call(
    method: str, service_url: str, path: str, activity: dict, *, max_attempts: int = MAX_ATTEMPTS
) -> httpx.Response:
    settings = get_settings()
    # Immediately before the token is attached: never to a host outside the list.
    if not service_url_allowed(service_url, settings):
        raise ConnectorError(0, "service_url_not_allowed")
    url = _norm_url(service_url) + path
    refreshed = False
    rejected: str | None = None
    for attempt in range(max_attempts):
        token = await bot_token(settings, rejected=rejected)
        rejected = None  # a refresh is forced only for the attempt right after a 401
        response = await _http(method, url, json=activity, headers={"Authorization": f"Bearer {token}"})
        if response.status_code == 429:
            if attempt + 1 >= max_attempts:
                raise ConnectorError(429, "rate_limited")
            try:
                delay = float(response.headers.get("Retry-After", "1"))
            except ValueError:
                delay = 1.0
            await _sleep(min(max(delay, 0.0), MAX_RETRY_AFTER))
            continue
        if response.status_code == 401 and not refreshed:
            refreshed = True  # once per call
            rejected = token
            continue
        if response.status_code >= 300:
            raise _error_for(response)
        return response
    raise ConnectorError(429, "rate_limited")


STREAM_MAX_ATTEMPTS = 2  # one try and one retry: a streaming request is never retried more


async def send_activity(
    service_url: str, conversation_id: str, activity: dict, *, max_attempts: int = MAX_ATTEMPTS
) -> str:
    """POST an activity; returns its id. `max_attempts` bounds the retries on 429
    (streaming requests pass `STREAM_MAX_ATTEMPTS`)."""
    path = f"/v3/conversations/{quote(conversation_id, safe='')}/activities"
    response = await _call("POST", service_url, path, activity, max_attempts=max_attempts)
    try:
        return str(response.json().get("id") or "")
    except (ValueError, AttributeError):
        return ""


async def update_activity(service_url: str, conversation_id: str, activity_id: str, activity: dict) -> None:
    path = f"/v3/conversations/{quote(conversation_id, safe='')}/activities/{quote(activity_id, safe='')}"
    await _call("PUT", service_url, path, activity)
