"""`TRET_FRAME_ANCESTORS` (config.py) and `build_security_headers` (main.py):
the opt-in that lets named hosts (Microsoft Teams) embed tret in an iframe.

The default must stay exactly what frontend/nginx.conf serves
(test_security_headers.py pins that); the setting is written into a response
header, so its validator is the injection defence and is tested as one.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tret.config import Settings, get_settings
from tret.main import CONTENT_SECURITY_POLICY, SECURITY_HEADERS, build_security_headers, create_app


@pytest.fixture(autouse=True)
def _fresh_settings(monkeypatch):
    monkeypatch.delenv("TRET_FRAME_ANCESTORS", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_default_headers_are_unchanged():
    built = build_security_headers(Settings())
    assert built == SECURITY_HEADERS
    assert list(built) == list(SECURITY_HEADERS)
    assert built["X-Frame-Options"] == "DENY"
    assert "frame-ancestors 'none'" in built["Content-Security-Policy"]
    assert built["Content-Security-Policy"] == CONTENT_SECURITY_POLICY


def test_with_ancestors_xfo_is_dropped_and_only_frame_ancestors_changes():
    built = build_security_headers(
        Settings(frame_ancestors="teams.microsoft.com, *.teams.microsoft.com, https://*.cloud.microsoft")
    )
    assert "X-Frame-Options" not in built
    assert built["X-Content-Type-Options"] == "nosniff"
    assert built["Referrer-Policy"] == SECURITY_HEADERS["Referrer-Policy"]
    expected = CONTENT_SECURITY_POLICY.replace(
        "frame-ancestors 'none'",
        "frame-ancestors 'self' https://teams.microsoft.com https://*.teams.microsoft.com "
        "https://*.cloud.microsoft",
    )
    assert built["Content-Security-Policy"] == expected


def test_an_api_response_carries_the_configured_headers(monkeypatch):
    monkeypatch.setenv("TRET_FRAME_ANCESTORS", "teams.microsoft.com,*.teams.microsoft.com")
    get_settings.cache_clear()
    response = TestClient(create_app()).get("/api/healthz")
    assert response.status_code == 200
    assert "x-frame-options" not in response.headers
    csp = response.headers["content-security-policy"]
    assert "frame-ancestors 'self' https://teams.microsoft.com https://*.teams.microsoft.com;" in csp
    assert "frame-ancestors 'none'" not in csp


@pytest.mark.parametrize(
    "bad",
    [
        "*",
        "http://x.com",
        "teams.microsoft.com; script-src *",
        "'self'",
        "'none'",
        "localhost",
        "a.com b.com",
        "https://",
        "x.com/path",
        "https://*",
        "*.com.*",
    ],
)
def test_the_validator_rejects_anything_that_is_not_a_plain_host_source(bad):
    with pytest.raises(ValueError):
        Settings(frame_ancestors=bad)


@pytest.mark.parametrize(
    "good", ["teams.microsoft.com", "*.teams.microsoft.com", "https://*.cloud.microsoft", "a-b.example.com:8443"]
)
def test_the_validator_accepts_host_sources(good):
    assert Settings(frame_ancestors=good).frame_ancestors == [good]


def test_blank_means_nobody():
    assert Settings(frame_ancestors="").frame_ancestors == []
    assert Settings().frame_ancestors in (None, [])


def test_the_env_variable_is_comma_separated(monkeypatch):
    monkeypatch.setenv("TRET_FRAME_ANCESTORS", "Teams.Microsoft.com, *.cloud.microsoft")
    assert Settings().frame_ancestors == ["teams.microsoft.com", "*.cloud.microsoft"]


def test_allowed_tenants_must_be_guids(monkeypatch):
    tid = "11111111-2222-3333-4444-555555555555"
    assert Settings(teams_allowed_tenants=f" {tid.upper()} ,").teams_allowed_tenants == [tid]
    with pytest.raises(ValueError):
        Settings(teams_allowed_tenants="contoso.onmicrosoft.com")
    monkeypatch.setenv("TRET_TEAMS_ALLOWED_TENANTS", tid)
    assert Settings().teams_allowed_tenants == [tid]
