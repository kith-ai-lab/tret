"""Microsoft Teams tab sign-in (tret/api/teams_auth.py), wired into
`api/auth.py::current_user` and `GET /api/auth/config`.

Entra tokens are signed locally against an RSA key served from a respx-mocked
`common` JWKS URL; the database is a real sqlite file (the same shims the
batch tests use), so link/unlink/replace and the unique constraints are the
real thing. The app is built with `create_app()` so the conditional router
mount is exercised too.
"""
from __future__ import annotations

import asyncio
import base64
import json
import time
import uuid
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import respx
from authlib.jose import JsonWebKey
from authlib.jose import jwt as jose_jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from tests.evals.golden_world import install_sqlite_type_shims
from tret.api import auth, oidc, teams_auth
from tret.api.auth import login_limiter
from tret.config import get_settings
from tret.db.engine import get_db
from tret.db.models import Base, ExternalIdentity, User, Workspace, WorkspaceMember
from tret.main import create_app

CLIENT_ID = "aaaaaaaa-0000-4000-8000-000000000001"
APP_ID_URI = "api://tret.example.test/botid-" + CLIENT_ID
TENANT = "11111111-2222-4333-8444-555555555555"
OTHER_TENANT = "99999999-2222-4333-8444-555555555555"
OID = "22222222-2222-4222-8222-222222222222"
OID2 = "33333333-3333-4333-8333-333333333333"
KID = "entra-test-kid"
TEAMS_WEB = "5e3ce6c0-2b1f-4285-8d4b-75ee78787346"
OUTLOOK_WEB = "bc59ab01-8403-45c6-8796-ac3ef710b3e3"
UNKNOWN_CLIENT = "00000000-1111-4222-8333-444444444444"

_RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _jwks(key, kid=KID) -> dict:
    return {
        "keys": [
            JsonWebKey.import_key(
                key.public_key(), {"kty": "RSA", "kid": kid, "use": "sig", "alg": "RS256"}
            ).as_dict()
        ]
    }


def _sign(*, key=_RSA_KEY, kid=KID, drop=(), **claims) -> str:
    now = int(time.time())
    payload = {
        "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0",
        "aud": CLIENT_ID,
        "tid": TENANT,
        "oid": OID,
        "scp": "access_as_user",
        "azp": TEAMS_WEB,
        "preferred_username": "alice@contoso.example",
        "iat": now,
        "nbf": now - 10,
        "exp": now + 300,
    }
    payload.update(claims)
    for name in drop:
        payload.pop(name, None)
    return jose_jwt.encode({"alg": "RS256", "kid": kid}, payload, key).decode("ascii")


def _sign_id(nonce: str, drop: tuple = (), **claims) -> str:
    """An ID token as Entra's implicit flow returns it to the link popup."""
    base = {
        "scp": None, "azp": None, "nonce": nonce,
        "preferred_username": "alice@contoso.example",
    }
    base.update(claims)
    drop = tuple(drop) + tuple(k for k, v in base.items() if v is None)
    return _sign(drop=drop, **{k: v for k, v in base.items() if v is not None})


def _b64(obj: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode("ascii")


def _unsigned() -> str:
    now = int(time.time())
    payload = {
        "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0",
        "aud": CLIENT_ID, "tid": TENANT, "oid": OID, "scp": "access_as_user", "exp": now + 300,
    }
    return f"{_b64({'alg': 'none', 'kid': KID})}.{_b64(payload)}."


def _hs256() -> str:
    now = int(time.time())
    payload = {
        "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0",
        "aud": CLIENT_ID, "tid": TENANT, "oid": OID, "scp": "access_as_user", "exp": now + 300,
    }
    return jose_jwt.encode({"alg": "HS256", "kid": KID}, payload, "attacker-secret").decode("ascii")


class World:
    def __init__(self, tmp_path):
        install_sqlite_type_shims()
        self.engine = create_async_engine(
            f"sqlite+aiosqlite:///{tmp_path / 'teams.db'}", poolclass=NullPool
        )
        self.factory = async_sessionmaker(self.engine, expire_on_commit=False)
        self.run(self._create())

    async def _create(self):
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    @staticmethod
    def run(coro):
        return asyncio.run(coro)

    def add_user(self, email="alice@example.com", **kw) -> uuid.UUID:
        async def go():
            async with self.factory() as db:
                user = User(id=uuid.uuid4(), email=email, display_name="Alice", role="analyst", **kw)
                db.add(user)
                await db.commit()
                return user.id

        return self.run(go())

    def get_user(self, user_id) -> User:
        async def go():
            async with self.factory() as db:
                return await db.get(User, user_id)

        return self.run(go())

    def update_user(self, user_id, **kw):
        async def go():
            async with self.factory() as db:
                user = await db.get(User, user_id)
                for k, v in kw.items():
                    setattr(user, k, v)
                await db.commit()

        self.run(go())

    def add_workspace(self, user_id, name="Team A", role="owner") -> uuid.UUID:
        async def go():
            async with self.factory() as db:
                ws = Workspace(id=uuid.uuid4(), name=name, kind="team")
                db.add(ws)
                await db.flush()
                db.add(WorkspaceMember(user_id=user_id, workspace_id=ws.id, role=role))
                await db.commit()
                return ws.id

        return self.run(go())

    def link(self, user_id, *, tenant=TENANT, oid=OID, label="alice@contoso.example") -> uuid.UUID:
        cv = auth.credential_version(self.get_user(user_id))

        async def go():
            async with self.factory() as db:
                row = ExternalIdentity(
                    user_id=user_id, provider="entra", tenant_id=tenant, subject=oid, label=label,
                    linked_cv=cv,
                )
                db.add(row)
                await db.commit()
                return row.id

        return self.run(go())

    def identities(self) -> list[ExternalIdentity]:
        async def go():
            async with self.factory() as db:
                return list((await db.execute(select(ExternalIdentity))).scalars().all())

        return self.run(go())


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    yield w
    w.run(w.engine.dispose())


def _reset():
    get_settings.cache_clear()
    oidc._jwks_cache.clear()
    login_limiter.reset()
    teams_auth._last_jwks_refetch = float("-inf")
    teams_auth._jwks_failed_until = float("-inf")


def _build_client(world, monkeypatch, *, enabled=True, **env):
    monkeypatch.delenv("TRET_OIDC_API_AUDIENCE", raising=False)
    monkeypatch.setenv("TRET_APP_URL", "https://tret.example.test/")
    for name in ("APP_ID_URI", "ALLOWED_TENANTS", "SCOPE", "CLIENT_ID", "EXTRA_CLIENT_IDS"):
        monkeypatch.delenv(f"TRET_TEAMS_{name}", raising=False)
    if enabled:
        monkeypatch.setenv("TRET_TEAMS_CLIENT_ID", CLIENT_ID)
    for name, value in env.items():
        monkeypatch.setenv(f"TRET_{name}", value)
    _reset()
    app = create_app()

    async def _db():
        async with world.factory() as session:
            yield session

    app.dependency_overrides[get_db] = _db
    return TestClient(app, base_url="https://tret.example.test")


@pytest.fixture
def jwks_mock():
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(teams_auth.ENTRA_JWKS_URL).mock(
            return_value=httpx.Response(200, json=_jwks(_RSA_KEY))
        )
        yield route


@pytest.fixture
def client(world, monkeypatch, jwks_mock):
    c = _build_client(world, monkeypatch)
    yield c
    _reset()


def _exchange(client, token):
    return client.post("/api/auth/teams/session", json={"token": token})


def _bearer(session_token) -> dict:
    return {"Authorization": f"Bearer {session_token}"}


def _cookie_for(user: User) -> str:
    return auth._serializer().dumps({"uid": str(user.id), "cv": auth.credential_version(user)})


def _linked_session(client, world, **user_kw) -> tuple[uuid.UUID, str]:
    uid = world.add_user(**user_kw)
    world.link(uid)
    response = _exchange(client, _sign())
    assert response.status_code == 200, response.text
    return uid, response.json()["session_token"]


# ── disabled by default ──────────────────────────────────────────────────────
def test_everything_is_off_without_a_client_id(world, monkeypatch, jwks_mock):
    c = _build_client(world, monkeypatch, enabled=False)
    try:
        assert c.post("/api/auth/teams/session", json={"token": "x"}).status_code == 404
        assert c.get("/api/auth/config").json()["teams_enabled"] is False
        # A tts_ credential is ignored (plain 401 from the unchanged path),
        # even a perfectly valid one minted while Teams was on.
        uid = world.add_user()
        world.link(uid)
        user = world.get_user(uid)
        token = teams_auth.issue_teams_session(
            user, world.identities()[0]
        )
        response = c.get("/api/auth/me", headers=_bearer(token))
        assert response.status_code == 401
        assert response.json()["detail"] == "Not authenticated"
        assert jwks_mock.call_count == 0
    finally:
        _reset()


def test_auth_config_reports_teams_enabled(client):
    assert client.get("/api/auth/config").json()["teams_enabled"] is True


# ── exchange: token verification ─────────────────────────────────────────────
def test_exchange_happy_path_v2_issuer(client, world):
    uid, session = _linked_session(client, world)
    me = client.get("/api/auth/me", headers=_bearer(session))
    assert me.status_code == 200
    assert me.json()["id"] == str(uid)


def test_exchange_sets_no_cookie_and_reports_expiry(client, world):
    world.link(world.add_user())
    response = _exchange(client, _sign())
    assert response.status_code == 200
    assert response.json()["expires_in"] == teams_auth.TEAMS_SESSION_MAX_AGE
    assert response.json()["session_token"].startswith("tts_")
    assert "set-cookie" not in response.headers


def test_exchange_happy_path_v1_issuer(client, world):
    world.link(world.add_user())
    token = _sign(iss=f"https://sts.windows.net/{TENANT}/", drop=("azp",), appid=TEAMS_WEB)
    assert _exchange(client, token).status_code == 200


def test_audience_may_be_a_list(client, world):
    world.link(world.add_user())
    assert _exchange(client, _sign(aud=["other", CLIENT_ID])).status_code == 200


def test_wrong_audience_is_refused(client, world):
    world.link(world.add_user())
    response = _exchange(client, _sign(aud="someone-else"))
    assert response.status_code == 401
    assert response.json()["detail"] == "Could not verify the Teams token"


def test_app_id_uri_audience_only_when_configured(world, monkeypatch, jwks_mock):
    world.link(world.add_user())
    token = _sign(aud=APP_ID_URI)
    c = _build_client(world, monkeypatch)
    assert _exchange(c, token).status_code == 401
    c = _build_client(world, monkeypatch, TEAMS_APP_ID_URI=APP_ID_URI)
    assert _exchange(c, token).status_code == 200
    _reset()


def test_issuer_for_a_different_tenant_than_tid_is_refused(client, world):
    world.link(world.add_user())
    token = _sign(iss=f"https://login.microsoftonline.com/{OTHER_TENANT}/v2.0")
    assert _exchange(client, token).status_code == 401
    token = _sign(iss=f"https://sts.windows.net/{OTHER_TENANT}/")
    assert _exchange(client, token).status_code == 401


def test_a_foreign_issuer_is_refused(client, world):
    world.link(world.add_user())
    assert _exchange(client, _sign(iss=f"https://evil.example/{TENANT}/v2.0")).status_code == 401


def test_missing_scope_is_refused(client, world):
    world.link(world.add_user())
    assert _exchange(client, _sign(scp="User.Read")).status_code == 401
    assert _exchange(client, _sign(drop=("scp",))).status_code == 401


def test_scope_must_be_a_whole_word(client, world):
    world.link(world.add_user())
    assert _exchange(client, _sign(scp="not_access_as_user_really")).status_code == 401
    assert _exchange(client, _sign(scp="User.Read access_as_user")).status_code == 200


def test_expired_token_is_refused(client, world):
    world.link(world.add_user())
    assert _exchange(client, _sign(exp=int(time.time()) - 600)).status_code == 401


def test_not_yet_valid_token_is_refused(client, world):
    world.link(world.add_user())
    assert _exchange(client, _sign(nbf=int(time.time()) + 600)).status_code == 401


@pytest.mark.parametrize("missing", ["tid", "oid", "exp", "iss", "aud"])
def test_missing_required_claims_are_refused(client, world, missing):
    world.link(world.add_user())
    assert _exchange(client, _sign(drop=(missing,))).status_code == 401


def test_non_guid_tid_or_oid_is_refused(client, world):
    world.link(world.add_user())
    assert _exchange(client, _sign(oid="not-a-guid")).status_code == 401
    bad = "contoso.onmicrosoft.com"
    assert _exchange(
        client, _sign(tid=bad, iss=f"https://login.microsoftonline.com/{bad}/v2.0")
    ).status_code == 401


def test_unsigned_hs256_and_wrong_key_tokens_are_refused(client, world):
    world.link(world.add_user())
    assert _exchange(client, _unsigned()).status_code == 401
    assert _exchange(client, _hs256()).status_code == 401
    # Right kid, signed by a key that is not in the JWKS.
    assert _exchange(client, _sign(key=_OTHER_KEY)).status_code == 401
    assert _exchange(client, "not.a.jwt").status_code == 401
    assert _exchange(client, "").status_code == 401


def test_tenant_allowlist(world, monkeypatch, jwks_mock):
    world.link(world.add_user())
    c = _build_client(world, monkeypatch, TEAMS_ALLOWED_TENANTS=f"{OTHER_TENANT},{TENANT.upper()}")
    assert _exchange(c, _sign()).status_code == 200
    c = _build_client(world, monkeypatch, TEAMS_ALLOWED_TENANTS=OTHER_TENANT)
    assert _exchange(c, _sign()).status_code == 401
    _reset()


def test_a_rotated_signing_key_is_picked_up_and_refetches_are_capped(
    client, world, jwks_mock, monkeypatch
):
    world.link(world.add_user())
    assert _exchange(client, _sign()).status_code == 200  # primes the cache
    assert jwks_mock.call_count == 1
    jwks_mock.mock(
        return_value=httpx.Response(
            200, json={"keys": _jwks(_RSA_KEY)["keys"] + _jwks(_OTHER_KEY, "rotated")["keys"]}
        )
    )
    assert _exchange(client, _sign(key=_OTHER_KEY, kid="rotated")).status_code == 200
    assert jwks_mock.call_count == 2
    # An unknown kid inside the 60 s window costs no further refetch...
    assert _exchange(client, _sign(kid="nope")).status_code == 401
    assert _exchange(client, _sign(kid="nope2")).status_code == 401
    assert jwks_mock.call_count == 2
    # ...and one refetch once the window has passed.
    monkeypatch.setattr(teams_auth, "_last_jwks_refetch", time.monotonic() - 61)
    assert _exchange(client, _sign(kid="nope3")).status_code == 401
    assert jwks_mock.call_count == 3


# ── exchange: account resolution ─────────────────────────────────────────────
# ── client application allowlist ─────────────────────────────────────────────
def test_known_client_ids_are_accepted_v2_azp_and_v1_appid(client, world):
    world.link(world.add_user())
    assert _exchange(client, _sign(azp=OUTLOOK_WEB)).status_code == 200
    v1 = {"iss": f"https://sts.windows.net/{TENANT}/"}
    assert _exchange(client, _sign(drop=("azp",), appid=TEAMS_WEB, **v1)).status_code == 200


def test_other_or_missing_client_ids_are_refused(client, world):
    world.link(world.add_user())
    assert _exchange(client, _sign(azp=UNKNOWN_CLIENT)).status_code == 401
    assert _exchange(client, _sign(drop=("azp",))).status_code == 401
    v1 = {"iss": f"https://sts.windows.net/{TENANT}/"}
    assert _exchange(client, _sign(drop=("azp",), appid=UNKNOWN_CLIENT, **v1)).status_code == 401
    assert _exchange(client, _sign(drop=("azp",), **v1)).status_code == 401
    # The v1 claim is not honoured on a v2 token, nor the v2 claim on a v1 token.
    assert _exchange(client, _sign(drop=("azp",), appid=TEAMS_WEB)).status_code == 401
    assert _exchange(client, _sign(azp=TEAMS_WEB, **v1)).status_code == 401


def test_extra_client_ids_can_be_configured(world, monkeypatch, jwks_mock):
    world.link(world.add_user())
    token = _sign(azp=UNKNOWN_CLIENT)
    c = _build_client(world, monkeypatch)
    assert _exchange(c, token).status_code == 401
    c = _build_client(world, monkeypatch, TEAMS_EXTRA_CLIENT_IDS=UNKNOWN_CLIENT)
    assert _exchange(c, token).status_code == 200
    _reset()


# ── input hardening ──────────────────────────────────────────────────────────
def test_a_deeply_nested_header_is_a_401_not_a_500(client, world):
    world.link(world.add_user())
    deep = "[" * 5000 + "]" * 5000  # stays under the size cap, far over the parser depth
    header = base64.urlsafe_b64encode(deep.encode()).rstrip(b"=").decode()
    response = _exchange(client, f"{header}.e30.sig")
    assert response.status_code == 401
    assert response.json()["detail"] == "Could not verify the Teams token"
    nested_kid = '{"kid":' + "[" * 5000 + "]" * 5000 + "}"
    header = base64.urlsafe_b64encode(nested_kid.encode()).rstrip(b"=").decode()
    assert _exchange(client, f"{header}.e30.sig").status_code == 401
    assert teams_auth._header_kid(f"{'[' * 200000}.x.y") is None


def test_oversize_input_is_a_422(client, world):
    cookies = {auth.SESSION_COOKIE: _cookie_for(world.get_user(world.add_user()))}
    big = "a" * (teams_auth.MAX_TOKEN_CHARS + 1)
    assert _exchange(client, big).status_code == 422
    assert client.post(
        "/api/auth/teams/link", json={"id_token": big, "state": "x"}, cookies=cookies
    ).status_code == 422
    assert client.post(
        "/api/auth/teams/link",
        json={"id_token": "x", "state": "a" * (teams_auth.MAX_STATE_CHARS + 1)},
        cookies=cookies,
    ).status_code == 422
    assert client.post(
        "/api/auth/teams/link/start", json={"login_hint": "a" * 321}, cookies=cookies
    ).status_code == 422


def test_unlinked_identity_gets_a_machine_readable_403_and_no_user_is_created(client, world):
    response = _exchange(client, _sign())
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "teams_not_linked"
    assert world.identities() == []

    async def count():
        async with world.factory() as db:
            return len((await db.execute(select(User))).scalars().all())

    assert world.run(count()) == 0


def test_a_disabled_user_is_refused(client, world):
    world.link(world.add_user(disabled=True))
    response = _exchange(client, _sign())
    assert response.status_code == 401
    assert response.json()["detail"] == "Account deactivated"


def test_a_credential_change_since_linking_unlinks_on_the_next_exchange(client, world):
    uid = world.add_user()
    world.link(uid)
    assert _exchange(client, _sign()).status_code == 200
    world.update_user(uid, session_epoch=1)
    response = _exchange(client, _sign())
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "teams_not_linked"
    assert world.identities() == []


def test_the_label_is_display_only(client, world):
    """A token for the linked (tid, oid) works whatever its username claim says."""
    world.link(world.add_user(), label="alice@contoso.example")
    assert _exchange(client, _sign(preferred_username="someone.else@contoso.example")).status_code == 200
    # ...and a matching name on a different oid gets nowhere.
    assert _exchange(client, _sign(oid=OID2)).status_code == 403


# ── the session token ────────────────────────────────────────────────────────
def test_session_token_is_rejected_after_a_session_epoch_bump(client, world):
    uid, session = _linked_session(client, world)
    assert client.get("/api/auth/me", headers=_bearer(session)).status_code == 200
    world.update_user(uid, session_epoch=1)
    assert client.get("/api/auth/me", headers=_bearer(session)).status_code == 401


def test_session_token_is_rejected_for_a_disabled_user(client, world):
    uid, session = _linked_session(client, world)
    world.update_user(uid, disabled=True)
    assert client.get("/api/auth/me", headers=_bearer(session)).status_code == 401


def test_session_token_is_rejected_after_unlink(client, world):
    uid, session = _linked_session(client, world)
    cookie = _cookie_for(world.get_user(uid))
    assert client.delete("/api/auth/teams/link", cookies={auth.SESSION_COOKIE: cookie}).status_code == 204
    assert client.get("/api/auth/me", headers=_bearer(session)).status_code == 401


def test_session_token_expires(client, world, monkeypatch):
    _uid, session = _linked_session(client, world)
    monkeypatch.setattr(teams_auth, "TEAMS_SESSION_MAX_AGE", -1)
    assert client.get("/api/auth/me", headers=_bearer(session)).status_code == 401


def test_a_tampered_session_token_is_rejected(client, world):
    _uid, session = _linked_session(client, world)
    flipped = session[:-2] + ("A" if session[-2] != "A" else "B") + session[-1]
    assert client.get("/api/auth/me", headers=_bearer(flipped)).status_code == 401
    assert client.get("/api/auth/me", headers=_bearer("tts_garbage")).status_code == 401
    assert client.get("/api/auth/me", headers=_bearer("tts_")).status_code == 401


def test_a_cookie_token_is_not_a_teams_token_and_vice_versa(client, world):
    uid, session = _linked_session(client, world)
    cookie = _cookie_for(world.get_user(uid))
    assert client.get("/api/auth/me", headers=_bearer("tts_" + cookie)).status_code == 401
    assert client.get(
        "/api/auth/me", cookies={auth.SESSION_COOKIE: session.removeprefix("tts_")}
    ).status_code == 401


def test_the_teams_session_wins_over_a_present_cookie(client, world):
    uid, session = _linked_session(client, world)
    other = world.add_user(email="bob@example.com")
    cookie = _cookie_for(world.get_user(other))
    me = client.get(
        "/api/auth/me", headers=_bearer(session), cookies={auth.SESSION_COOKIE: cookie}
    )
    assert me.status_code == 200
    assert me.json()["id"] == str(uid)
    # And a bad tts_ credential is not rescued by a good cookie.
    bad = client.get(
        "/api/auth/me", headers=_bearer("tts_bad"), cookies={auth.SESSION_COOKIE: cookie}
    )
    assert bad.status_code == 401


def test_other_bearer_credentials_still_fall_through_to_the_cookie(client, world):
    uid = world.add_user()
    cookie = _cookie_for(world.get_user(uid))
    me = client.get(
        "/api/auth/me", headers=_bearer("eyJsomething"), cookies={auth.SESSION_COOKIE: cookie}
    )
    assert me.status_code == 200


# ── linking: start ───────────────────────────────────────────────────────────
def _cookies(world, uid) -> dict:
    return {auth.SESSION_COOKIE: _cookie_for(world.get_user(uid))}


def _start(client, world, uid, **body):
    return client.post("/api/auth/teams/link/start", json=body, cookies=_cookies(world, uid))


def _begin(client, world, uid, **body) -> tuple[str, str]:
    """Run `/link/start`; return (nonce, state) as the popup would see them."""
    response = _start(client, world, uid, **body)
    assert response.status_code == 200, response.text
    query = parse_qs(urlsplit(response.json()["authorize_url"]).query)
    assert query["state"] == [response.json()["state"]]
    return query["nonce"][0], response.json()["state"]


def _finish(client, world, uid, id_token, state):
    return client.post(
        "/api/auth/teams/link", json={"id_token": id_token, "state": state}, cookies=_cookies(world, uid)
    )


def test_link_start_builds_the_entra_authorize_url(client, world):
    uid = world.add_user()
    response = _start(client, world, uid, login_hint="alice@contoso.example")
    assert response.status_code == 200
    url = urlsplit(response.json()["authorize_url"])
    assert f"{url.scheme}://{url.netloc}{url.path}" == (
        "https://login.microsoftonline.com/organizations/oauth2/v2.0/authorize"
    )
    q = {k: v[0] for k, v in parse_qs(url.query).items()}
    assert q["client_id"] == CLIENT_ID
    assert q["response_type"] == "id_token"
    assert q["response_mode"] == "fragment"
    assert q["redirect_uri"] == "https://tret.example.test/teams/link"
    assert q["scope"] == "openid profile"
    assert q["prompt"] == "select_account"
    assert q["login_hint"] == "alice@contoso.example"
    assert len(q["nonce"]) >= 40
    assert q["state"] == response.json()["state"]
    assert "login_hint" not in parse_qs(urlsplit(_start(client, world, uid).json()["authorize_url"]).query)
    # Two starts never share a nonce.
    assert _begin(client, world, uid)[0] != _begin(client, world, uid)[0]


def test_link_start_uses_the_single_allowed_tenant_as_authority(world, monkeypatch, jwks_mock):
    c = _build_client(world, monkeypatch, TEAMS_ALLOWED_TENANTS=TENANT)
    uid = world.add_user()
    try:
        url = _start(c, world, uid).json()["authorize_url"]
        assert url.startswith(f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/authorize?")
    finally:
        _reset()


@pytest.mark.parametrize("app_url", ["", "http://tret.example.test", "ftp://x.example", "not a url"])
def test_link_start_needs_a_public_https_app_url(world, monkeypatch, jwks_mock, app_url):
    c = _build_client(world, monkeypatch)
    monkeypatch.setenv("TRET_APP_URL", app_url)
    get_settings.cache_clear()
    uid = world.add_user()
    try:
        response = _start(c, world, uid)
        assert response.status_code == 400
        assert "TRET_APP_URL" in response.json()["detail"]
    finally:
        _reset()


def test_link_start_allows_a_localhost_dev_server(world, monkeypatch, jwks_mock):
    c = _build_client(world, monkeypatch)
    monkeypatch.setenv("TRET_APP_URL", "http://localhost:5173")
    get_settings.cache_clear()
    uid = world.add_user()
    try:
        assert _start(c, world, uid).status_code == 200
    finally:
        _reset()


def test_link_endpoints_need_a_cookie_session_not_a_teams_one(client, world):
    assert client.post("/api/auth/teams/link/start", json={}).status_code == 401
    assert client.post("/api/auth/teams/link", json={"id_token": "x", "state": "y"}).status_code == 401
    assert client.get("/api/auth/teams/link").status_code == 401
    assert client.delete("/api/auth/teams/link").status_code == 401
    _uid, session = _linked_session(client, world)
    assert client.post(
        "/api/auth/teams/link/start", json={}, headers=_bearer(session)
    ).status_code == 403
    assert client.post(
        "/api/auth/teams/link", json={"id_token": "x", "state": "y"}, headers=_bearer(session)
    ).status_code == 403
    # Reading and removing the link stay available.
    assert client.get("/api/auth/teams/link", headers=_bearer(session)).json()["linked"] is True


# ── linking: finish ──────────────────────────────────────────────────────────
def test_link_happy_path_then_status_exchange_and_unlink(client, world):
    uid = world.add_user()
    nonce, state = _begin(client, world, uid)
    assert client.get("/api/auth/teams/link", cookies=_cookies(world, uid)).json()["linked"] is False

    response = _finish(client, world, uid, _sign_id(nonce), state)
    assert response.status_code == 200, response.text
    assert response.json() == {"linked": True, "tenant_id": TENANT, "label": "alice@contoso.example"}
    assert "session_token" not in response.json()

    # The tab then runs the ordinary exchange.
    session = _exchange(client, _sign()).json()["session_token"]
    assert client.get("/api/auth/me", headers=_bearer(session)).json()["id"] == str(uid)

    status = client.get("/api/auth/teams/link", cookies=_cookies(world, uid)).json()
    assert status["linked"] is True and status["tenant_id"] == TENANT and status["linked_at"]
    assert client.delete("/api/auth/teams/link", cookies=_cookies(world, uid)).status_code == 204
    assert world.identities() == []
    assert client.delete("/api/auth/teams/link", cookies=_cookies(world, uid)).status_code == 204


def test_the_linked_credential_version_is_recorded(client, world):
    uid = world.add_user()
    nonce, state = _begin(client, world, uid)
    assert _finish(client, world, uid, _sign_id(nonce), state).status_code == 200
    assert world.identities()[0].linked_cv == auth.credential_version(world.get_user(uid))


@pytest.mark.parametrize(
    "tamper",
    [
        pytest.param(lambda n: _sign_id("a-different-nonce"), id="wrong-nonce"),
        pytest.param(lambda n: _sign_id(n, aud="someone-else"), id="wrong-aud"),
        pytest.param(lambda n: _sign_id(n, aud=APP_ID_URI), id="app-id-uri-aud"),
        pytest.param(lambda n: _sign_id(n, drop=("nonce",)), id="no-nonce"),
        pytest.param(lambda n: _sign_id(n, iss=f"https://sts.windows.net/{TENANT}/"), id="v1-issuer"),
        pytest.param(
            lambda n: _sign_id(n, iss=f"https://login.microsoftonline.com/{OTHER_TENANT}/v2.0"),
            id="issuer-for-other-tenant",
        ),
        pytest.param(lambda n: _sign_id(n, exp=int(time.time()) - 600), id="expired"),
        pytest.param(lambda n: _sign_id(n, key=_OTHER_KEY), id="wrong-key"),
        pytest.param(lambda n: _unsigned(), id="unsigned"),
        pytest.param(lambda n: "junk", id="junk"),
    ],
)
def test_a_bad_id_token_is_refused_and_links_nothing(client, world, tamper):
    uid = world.add_user()
    nonce, state = _begin(client, world, uid)
    response = _finish(client, world, uid, tamper(nonce), state)
    assert response.status_code == 401
    assert response.json()["detail"] == "Could not verify the Microsoft sign-in"
    assert world.identities() == []


def test_id_token_tenant_allowlist(world, monkeypatch, jwks_mock):
    c = _build_client(world, monkeypatch, TEAMS_ALLOWED_TENANTS=OTHER_TENANT)
    uid = world.add_user()
    try:
        nonce, state = _begin(c, world, uid)
        assert _finish(c, world, uid, _sign_id(nonce), state).status_code == 401
    finally:
        _reset()


def test_a_bad_expired_or_foreign_state_is_a_400(client, world, monkeypatch):
    uid = world.add_user()
    nonce, state = _begin(client, world, uid)
    token = _sign_id(nonce)
    for bad in ("garbage", state[:-3] + "xyz", ""):
        r = _finish(client, world, uid, token, bad)
        assert r.status_code == 400 and r.json()["detail"] == "This link request is invalid or has expired"
    # A session cookie value is not a link state (different salt).
    assert _finish(client, world, uid, token, _cookie_for(world.get_user(uid))).status_code == 400
    # Expired.
    monkeypatch.setattr(teams_auth, "LINK_STATE_MAX_AGE", -1)
    assert _finish(client, world, uid, token, state).status_code == 400
    assert world.identities() == []


def test_a_state_minted_for_someone_else_is_refused(client, world):
    """The attack the redesign closes: the state (and the popup URL) of one
    account must not let another signed-in account bind the Microsoft identity."""
    victim = world.add_user(email="victim@example.com")
    attacker = world.add_user(email="attacker@example.com")
    nonce, state = _begin(client, world, attacker)
    response = _finish(client, world, victim, _sign_id(nonce), state)
    assert response.status_code == 400
    assert world.identities() == []


def test_the_state_dies_with_the_credential_version(client, world):
    uid = world.add_user()
    nonce, state = _begin(client, world, uid)
    world.update_user(uid, session_epoch=1)
    assert _finish(client, world, uid, _sign_id(nonce), state).status_code == 400
    assert world.identities() == []


def test_an_identity_linked_to_another_user_is_a_409(client, world):
    owner = world.add_user(email="owner@example.com")
    world.link(owner)
    intruder = world.add_user(email="intruder@example.com")
    nonce, state = _begin(client, world, intruder)
    response = _finish(client, world, intruder, _sign_id(nonce), state)
    assert response.status_code == 409
    assert response.json()["detail"] == "This Microsoft account is already linked to another tret account"
    assert [i.user_id for i in world.identities()] == [owner]


def test_relinking_the_same_identity_is_idempotent_and_refreshes_the_credential_version(client, world):
    uid = world.add_user()
    for _ in range(2):
        nonce, state = _begin(client, world, uid)
        assert _finish(client, world, uid, _sign_id(nonce), state).status_code == 200
    assert len(world.identities()) == 1
    world.update_user(uid, session_epoch=1)  # now the stored cv is stale...
    nonce, state = _begin(client, world, uid)
    assert _finish(client, world, uid, _sign_id(nonce), state).status_code == 200
    assert _exchange(client, _sign()).status_code == 200  # ...until the person re-links


def test_linking_a_new_account_replaces_the_previous_one(client, world):
    uid = world.add_user()
    nonce, state = _begin(client, world, uid)
    assert _finish(client, world, uid, _sign_id(nonce), state).status_code == 200
    old_session = _exchange(client, _sign()).json()["session_token"]
    nonce, state = _begin(client, world, uid)
    assert _finish(client, world, uid, _sign_id(nonce, oid=OID2), state).status_code == 200
    assert [(r.subject, r.user_id) for r in world.identities()] == [(OID2, uid)]
    assert client.get("/api/auth/me", headers=_bearer(old_session)).status_code == 401
    assert _exchange(client, _sign()).status_code == 403
    assert _exchange(client, _sign(oid=OID2)).status_code == 200


def test_a_race_on_the_bind_is_a_409_not_a_500(client, world, monkeypatch):
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy.ext.asyncio import AsyncSession

    uid = world.add_user()
    nonce, state = _begin(client, world, uid)

    async def boom(self, *a, **k):
        raise IntegrityError("insert", {}, Exception("unique"))

    monkeypatch.setattr(AsyncSession, "flush", boom)
    response = _finish(client, world, uid, _sign_id(nonce), state)
    assert response.status_code == 409
    assert response.json()["detail"] == "Could not link this Microsoft account. Try again."


# ── a Teams-authenticated request is never given a cookie ───────────────────
def test_switching_workspace_with_a_teams_session_sets_no_cookie(client, world):
    uid, session = _linked_session(client, world)
    wid = world.add_workspace(uid)
    response = client.post("/api/auth/workspace", json={"workspace_id": str(wid)}, headers=_bearer(session))
    assert response.status_code == 200, response.text
    assert response.json()["current_workspace_id"] == str(wid)
    assert "set-cookie" not in response.headers
    # Control: the same call from a cookie session does mint one.
    cookie_response = client.post(
        "/api/auth/workspace", json={"workspace_id": str(wid)}, cookies=_cookies(world, uid)
    )
    assert auth.SESSION_COOKIE in cookie_response.headers.get("set-cookie", "")


def test_creating_a_team_with_a_teams_session_sets_no_cookie(client, world):
    _uid, session = _linked_session(client, world)
    response = client.post("/api/workspaces", json={"name": "Fresh team"}, headers=_bearer(session))
    assert response.status_code == 200, response.text
    assert "set-cookie" not in response.headers


def test_archiving_a_team_with_a_teams_session_sets_no_cookie(client, world):
    uid, session = _linked_session(client, world)
    wid = world.add_workspace(uid, name="Doomed")
    response = client.post(
        f"/api/workspaces/{wid}/archive", json={"confirm_name": "Doomed"}, headers=_bearer(session)
    )
    assert response.status_code == 200, response.text
    assert "set-cookie" not in response.headers


def test_changing_the_password_with_a_teams_session_sets_no_cookie(client, world, monkeypatch):
    from argon2 import PasswordHasher

    old = "correct horse battery staple"
    uid = world.add_user(password_hash=PasswordHasher().hash(old))
    world.link(uid)
    session = _exchange(client, _sign()).json()["session_token"]
    monkeypatch.setenv("TRET_AUTH_MODE", "password")
    get_settings.cache_clear()
    response = client.post(
        "/api/auth/password",
        json={"current_password": old, "new_password": "a brand new passphrase 42"},
        headers=_bearer(session),
    )
    assert response.status_code == 200, response.text
    assert "set-cookie" not in response.headers


# ── mixed credentials ────────────────────────────────────────────────────────
def test_a_cookie_for_another_user_does_not_pick_the_workspace(client, world):
    teams_user, session = _linked_session(client, world)
    mine = world.add_workspace(teams_user, name="Mine")
    mine2 = world.add_workspace(teams_user, name="Mine too")
    other = world.add_user(email="bob@example.com")
    bobs = world.add_workspace(other, name="Bob's")
    bob_cookie = auth._serializer().dumps(
        {"uid": str(other), "cv": auth.credential_version(world.get_user(other)), "wid": str(bobs)}
    )
    mixed = {auth.SESSION_COOKIE: bob_cookie}

    me = client.get("/api/auth/me", headers=_bearer(session), cookies=mixed)
    assert me.status_code == 200
    assert me.json()["id"] == str(teams_user)
    assert me.json()["current_workspace_id"] != str(bobs)
    assert {w["id"] for w in me.json()["workspaces"]} == {str(mine), str(mine2)}

    headers = {**_bearer(session), "X-Tret-Workspace": str(bobs)}
    probe = client.get("/api/auth/me", headers=headers, cookies=mixed)
    assert probe.json()["current_workspace_id"] != str(bobs)


def test_me_honours_the_workspace_header_for_a_teams_session(client, world):
    uid, session = _linked_session(client, world)
    first = world.add_workspace(uid, name="First")
    second = world.add_workspace(uid, name="Second")
    for wid in (first, second):
        me = client.get(
            "/api/auth/me", headers={**_bearer(session), "X-Tret-Workspace": str(wid)}
        )
        assert me.json()["current_workspace_id"] == str(wid)
    # Not a member of it / malformed: falls back to the default, never to it.
    stranger = world.add_workspace(world.add_user(email="s@example.com"), name="Stranger")
    for bad in (str(stranger), "not-a-uuid"):
        me = client.get("/api/auth/me", headers={**_bearer(session), "X-Tret-Workspace": bad})
        assert me.status_code == 200
        assert me.json()["current_workspace_id"] in (str(first), str(second))


def test_current_workspace_ignores_the_cookie_of_a_teams_request(world):
    """api/workspace.py::current_workspace, called directly: the cookie's `wid`
    is not consulted when the request was authenticated by a Teams token."""
    from fastapi import HTTPException
    from starlette.requests import Request

    from tret.api.workspace import current_workspace

    uid = world.add_user()
    mine = world.add_workspace(uid, name="Mine")
    cookie_ws = world.add_workspace(uid, name="Cookie's pick")
    cookie = auth._serializer().dumps(
        {"uid": str(uid), "cv": auth.credential_version(world.get_user(uid)), "wid": str(cookie_ws)}
    )

    def make(auth_via, *, header=None):
        headers = [
            (b"cookie", f"{auth.SESSION_COOKIE}={cookie}".encode()),
            (b"authorization", b"Bearer tts_x"),
        ]
        if header:
            headers.append((b"x-tret-workspace", header.encode()))
        request = Request({"type": "http", "headers": headers})
        if auth_via:
            request.state.auth_via = auth_via
        return request

    async def go(request):
        async with world.factory() as db:
            user = await db.get(User, uid)
            return (await current_workspace(request, user=user, db=db)).id

    # Control: without the Teams marker the cookie's workspace is honoured.
    assert world.run(go(make(None))) == cookie_ws
    # With it, the cookie is ignored: two workspaces and no header is a 409...
    with pytest.raises(HTTPException) as excinfo:
        world.run(go(make("teams")))
    assert excinfo.value.status_code == 409
    # ...and the header selects.
    assert world.run(go(make("teams", header=str(mine)))) == mine


# ── binding only the account the tab expects ─────────────────────────────────
def _begin_expecting(client, world, uid, tenant=TENANT, oid=OID):
    return _begin(client, world, uid, expected_tenant_id=tenant, expected_object_id=oid)


def test_the_expected_account_is_bound(client, world):
    uid = world.add_user()
    nonce, state = _begin_expecting(client, world, uid, TENANT.upper(), OID.upper())
    response = _finish(client, world, uid, _sign_id(nonce), state)
    assert response.status_code == 200, response.text
    assert [(i.tenant_id, i.subject) for i in world.identities()] == [(TENANT, OID)]


@pytest.mark.parametrize(
    "claims", [{"oid": OID2}, {"tid": OTHER_TENANT, "iss": f"https://login.microsoftonline.com/{OTHER_TENANT}/v2.0"}],
    ids=["other-oid", "other-tid"],
)
def test_a_different_account_than_expected_is_refused_and_leaves_the_old_link(client, world, claims):
    uid = world.add_user()
    world.link(uid)
    before = [(i.id, i.tenant_id, i.subject) for i in world.identities()]
    nonce, state = _begin_expecting(client, world, uid)
    response = _finish(client, world, uid, _sign_id(nonce, **claims), state)
    assert response.status_code == 400
    assert response.json()["detail"] == {
        "code": "teams_wrong_account",
        "message": "That Microsoft account is different from the one signed in to Teams. "
        "Pick the same account and try again.",
    }
    assert [(i.id, i.tenant_id, i.subject) for i in world.identities()] == before


def test_a_wrong_account_with_no_prior_link_writes_nothing(client, world):
    uid = world.add_user()
    nonce, state = _begin_expecting(client, world, uid)
    assert _finish(client, world, uid, _sign_id(nonce, oid=OID2), state).status_code == 400
    assert world.identities() == []


@pytest.mark.parametrize(
    "body",
    [
        {"expected_tenant_id": TENANT},
        {"expected_object_id": OID},
        {"expected_tenant_id": "nope", "expected_object_id": OID},
        {"expected_tenant_id": TENANT, "expected_object_id": "nope"},
    ],
)
def test_expected_account_must_be_a_complete_guid_pair(client, world, body):
    assert _start(client, world, world.add_user(), **body).status_code == 422


def test_no_expected_account_links_whatever_was_picked(client, world):
    uid = world.add_user()
    nonce, state = _begin(client, world, uid)
    assert _finish(client, world, uid, _sign_id(nonce, oid=OID2), state).status_code == 200


# ── Microsoft unreachable ────────────────────────────────────────────────────
UNREACHABLE = "Teams sign-in is unavailable: the server could not reach Microsoft"


def test_egress_off_is_a_clean_503(world, monkeypatch, jwks_mock):
    c = _build_client(world, monkeypatch, EGRESS="off")
    try:
        response = _exchange(c, _sign())
        assert response.status_code == 503
        assert response.json()["detail"] == UNREACHABLE
        assert jwks_mock.call_count == 0
    finally:
        _reset()


def test_a_failed_jwks_fetch_is_remembered_for_a_while(client, world, jwks_mock, monkeypatch):
    jwks_mock.mock(return_value=httpx.Response(500))
    first = _exchange(client, _sign())
    assert first.status_code == 503 and first.json()["detail"] == UNREACHABLE
    assert jwks_mock.call_count == 1
    # Inside the window: no outbound request at all.
    for _ in range(3):
        assert _exchange(client, _sign()).status_code == 503
    assert jwks_mock.call_count == 1
    # After it, one new attempt; and once Microsoft is back, normal service.
    monkeypatch.setattr(teams_auth, "_jwks_failed_until", time.monotonic() - 1)
    jwks_mock.mock(return_value=httpx.Response(200, json=_jwks(_RSA_KEY)))
    world.link(world.add_user())
    assert _exchange(client, _sign()).status_code == 200
    assert jwks_mock.call_count == 2


def test_a_failed_refetch_keeps_serving_the_cached_keys(client, world, jwks_mock):
    world.link(world.add_user())
    assert _exchange(client, _sign()).status_code == 200  # warm cache
    jwks_mock.mock(return_value=httpx.Response(500))
    assert _exchange(client, _sign(kid="unknown")).status_code == 401  # refetch fails, old keys kept
    assert _exchange(client, _sign()).status_code == 200  # known kid unaffected
