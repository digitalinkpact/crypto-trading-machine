"""Forwarded headers can never grant access; client IPs need a verified proxy.

Every request goes through the real auth middleware, auth routes and API routes
in an isolated FastAPI app with simulated peer addresses (httpx ASGI transport,
no sockets). Trading actions are mocks that record whether they were reached.
"""
from __future__ import annotations

import warnings
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from app.auth import auth_guard, auth_router
from app.auth import middleware as auth_middleware
from app.auth import service as auth_service
from app.config import Settings

with warnings.catch_warnings():
    warnings.filterwarnings("ignore", message="'crypt' is deprecated", category=DeprecationWarning)
    from app.api import routes

ALLOWLISTED = "10.0.0.5"
ATTACKER = "203.0.113.9"
PROXY = "10.0.0.2"
REAL_CLIENT = "198.51.100.7"


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


@pytest.fixture
def harness(monkeypatch):
    state = {"settings": _settings()}
    for module in (auth_middleware, auth_service, routes):
        monkeypatch.setattr(module, "get_settings", lambda: state["settings"])
    actions = SimpleNamespace(
        state=SimpleNamespace(mode="live", running=False),
        start=AsyncMock(), stop=AsyncMock(), tick=AsyncMock(return_value={"status": "ok"}),
        liquidate_managed_positions=AsyncMock(return_value={"status": "blocked"}),
        resume_after_drawdown_halt=AsyncMock(),
    )
    monkeypatch.setattr(routes, "autopilot", actions)
    save_risk, save_credentials = Mock(return_value={}), Mock()
    monkeypatch.setattr(routes, "save_risk_settings", save_risk)
    monkeypatch.setattr(routes, "save_binance_credentials", save_credentials)
    app = FastAPI()
    app.middleware("http")(auth_guard)
    app.include_router(auth_router)
    app.include_router(routes.router)

    def client(peer: str, base_url: str = "http://bot.test", **kw):
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=(peer, 40000)),
            base_url=base_url, **kw,
        )

    def configure(**overrides):
        state["settings"] = _settings(**overrides)

    def untouched() -> bool:
        return not any((
            actions.start.called, actions.stop.called, actions.tick.called,
            actions.liquidate_managed_positions.called, actions.resume_after_drawdown_halt.called,
            save_risk.called, save_credentials.called,
        ))

    return SimpleNamespace(client=client, configure=configure, actions=actions,
                           untouched=untouched, save_risk=save_risk)


PRIVILEGED = [
    ("POST", "/autopilot/tick", {}, {"X-Tick-Confirmation": "RUN_ONE_LIVE_TICK"}),
    ("POST", "/autopilot/liquidate-managed", {"confirmation": "LIQUIDATE MANAGED POSITIONS"}, {}),
    ("POST", "/autopilot/drawdown-recovery", {"confirmation": "RESUME_LIVE_ENTRIES", "reason": "x"}, {}),
    ("POST", "/autopilot/start", {}, {}),
    ("POST", "/autopilot/stop", {}, {}),
    ("POST", "/settings/risk", {"max_open_positions": "12"}, {}),
    ("POST", "/settings/credentials", {"api_key": "k", "api_secret": "s"}, {}),
    ("POST", "/settings/mode", {"mode": "live"}, {}),
    ("GET", "/history/reconciliation-states", None, {}),
    ("GET", "/autopilot/status", None, {}),
]
SPOOFS = [
    {"X-Forwarded-For": ALLOWLISTED},
    {"X-Forwarded-For": f"{ALLOWLISTED}, {ATTACKER}"},
    {"X-Forwarded-For": f"{ATTACKER}, {ALLOWLISTED}"},
    {"X-Forwarded-For": ALLOWLISTED, "X-Real-IP": ALLOWLISTED, "Forwarded": f"for={ALLOWLISTED}"},
]


async def _call(client, method, path, form, headers, extra=None):
    merged = {"Accept": "application/json", **headers, **(extra or {})}
    if method == "GET":
        return await client.get(path, headers=merged)
    return await client.post(path, data=form or {}, headers=merged)


@pytest.mark.parametrize("config", [
    {"force_https": True, "auth_ip_allowlist": ALLOWLISTED},
    {"force_https": False, "auth_ip_allowlist": ALLOWLISTED},
    {"force_https": True, "auth_ip_allowlist": ALLOWLISTED, "auth_trusted_proxies": PROXY},
], ids=["force-https", "plain", "trusted-proxy-configured"])
@pytest.mark.parametrize("spoof", SPOOFS, ids=["single", "left", "right", "all-headers"])
async def test_spoofed_forwarding_headers_never_bypass_authentication(harness, config, spoof):
    harness.configure(**config)
    async with harness.client(ATTACKER, base_url="https://bot.test") as client:
        for method, path, form, headers in PRIVILEGED:
            response = await _call(client, method, path, form, headers,
                                    {**spoof, "X-Forwarded-Proto": "https"})
            assert response.status_code == 401, (path, response.status_code)
    assert harness.untouched()


@pytest.mark.parametrize("peer", [ALLOWLISTED, PROXY, "127.0.0.1"])
async def test_allowlisted_or_proxy_peer_still_needs_a_session(harness, peer):
    harness.configure(auth_ip_allowlist=f"{ALLOWLISTED},{PROXY},127.0.0.1", auth_trusted_proxies=PROXY)
    async with harness.client(peer) as client:
        for method, path, form, headers in PRIVILEGED:
            response = await _call(client, method, path, form, headers,
                                    {"X-Forwarded-For": ALLOWLISTED})
            assert response.status_code == 401, (peer, path)
    assert harness.untouched()


# ── client IP recorded by the real auth routes ───────────────────────────


async def _recorded_client_ip(harness, peer: str, headers) -> str:
    """IP the real /auth/logout route records in the persisted audit log."""
    async with harness.client(peer, base_url="https://bot.test", cookies={"session": "any"}) as client:
        response = await client.post("/auth/logout", headers=headers, follow_redirects=False)
    assert response.status_code == 303
    audit = auth_service.storage.recent_audit(limit=1)[0]
    assert audit["action"] == "logout"
    return audit["ip"]


@pytest.mark.parametrize(
    ("config", "peer", "headers", "expected"),
    [
        ({}, ATTACKER, {"X-Forwarded-For": ALLOWLISTED}, ATTACKER),
        ({"force_https": True}, ATTACKER, {"X-Forwarded-For": ALLOWLISTED, "X-Forwarded-Proto": "https"}, ATTACKER),
        ({"auth_trusted_proxies": PROXY}, ATTACKER, {"X-Forwarded-For": ALLOWLISTED}, ATTACKER),
        ({"auth_trusted_proxies": PROXY}, PROXY, {"X-Forwarded-For": REAL_CLIENT}, REAL_CLIENT),
        ({"auth_trusted_proxies": f"{PROXY},10.0.0.3"}, PROXY,
         {"X-Forwarded-For": f"{ALLOWLISTED}, {REAL_CLIENT}, 10.0.0.3"}, REAL_CLIENT),
        ({"auth_trusted_proxies": "10.0.0.0/24"}, PROXY, {"X-Forwarded-For": f"{REAL_CLIENT}, 10.0.0.9"}, REAL_CLIENT),
        ({"auth_trusted_proxies": PROXY}, PROXY, {}, PROXY),
        ({"auth_trusted_proxies": PROXY}, PROXY, {"X-Forwarded-For": f"{REAL_CLIENT}, not-an-ip"}, PROXY),
        ({"auth_trusted_proxies": PROXY}, PROXY, {"X-Forwarded-For": f"{REAL_CLIENT}:4431"}, PROXY),
        ({"auth_trusted_proxies": PROXY}, PROXY, {"X-Forwarded-For": " , "}, PROXY),
        ({"auth_trusted_proxies": "not-a-network"}, PROXY, {"X-Forwarded-For": REAL_CLIENT}, PROXY),
        ({"auth_trusted_proxies": f"{PROXY},garbage"}, PROXY, {"X-Forwarded-For": REAL_CLIENT}, PROXY),
        ({"auth_trusted_proxies": "0.0.0.0/0"}, ATTACKER, {"X-Forwarded-For": ALLOWLISTED}, ATTACKER),
        ({"auth_trusted_proxies": "::/0"}, "2001:db8::1", {"X-Forwarded-For": ALLOWLISTED}, "2001:db8::1"),
    ],
    ids=["no-proxy", "force-https-alone", "untrusted-peer", "trusted-proxy", "proxy-chain",
         "proxy-cidr", "trusted-no-header", "malformed-entry", "entry-with-port", "empty-entries",
         "invalid-config", "partially-invalid-config", "catch-all-v4", "catch-all-v6"],
)
async def test_client_ip_requires_a_verified_trusted_proxy(harness, config, peer, headers, expected):
    harness.configure(**config)
    assert await _recorded_client_ip(harness, peer, headers) == expected


async def test_repeated_forwarded_for_headers_are_ignored(harness):
    harness.configure(auth_trusted_proxies=PROXY)
    headers = [("X-Forwarded-For", REAL_CLIENT), ("X-Forwarded-For", ALLOWLISTED)]
    assert await _recorded_client_ip(harness, PROXY, headers) == PROXY


@pytest.mark.parametrize(
    ("config", "peer", "redirected"),
    [
        ({"force_https": True}, ATTACKER, True),
        ({"force_https": True, "auth_trusted_proxies": PROXY}, ATTACKER, True),
        ({"force_https": True, "auth_trusted_proxies": PROXY}, PROXY, False),
    ],
    ids=["no-proxy", "untrusted-peer", "trusted-proxy"],
)
async def test_forwarded_proto_is_only_trusted_from_a_trusted_proxy(harness, config, peer, redirected):
    harness.configure(**config)
    async with harness.client(peer) as client:
        response = await client.get("/autopilot/status", headers={
            "X-Forwarded-Proto": "https", "Accept": "application/json",
        })
    assert (response.status_code == 308) is redirected
    if not redirected:
        assert response.status_code == 401


def test_https_session_cookie_has_security_attributes(monkeypatch):
    from fastapi.responses import Response
    from app.auth import routes as auth_routes

    monkeypatch.setattr(auth_routes, "get_settings", lambda: _settings(force_https=True))
    response = Response()
    auth_routes._set_session_cookie(
        response, token="test-token", expires=datetime.now(timezone.utc) + timedelta(hours=1)
    )
    cookie = response.headers["set-cookie"].lower()
    assert "secure" in cookie and "httponly" in cookie and "samesite=lax" in cookie


# ── sessions, same-origin and confirmations still govern access ──────────


def _session_cookie(*, expired: bool = False) -> str:
    storage = auth_service.storage
    user_id = storage.create_user(email=f"owner{datetime.now().timestamp()}@example.com", password_hash="x")
    storage.mark_email_verified(user_id)
    if not expired:
        return auth_service._issue_session(user_id=user_id, remember=False, ip=None, user_agent=None).raw_token
    raw = "expired-token-value"
    storage.create_session(
        token_hash=auth_service._sha(raw), user_id=user_id,
        expires_at=(datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),
        ip=None, user_agent=None,
    )
    return raw


async def test_valid_session_reaches_privileged_routes(harness):
    token = _session_cookie()
    async with harness.client(ATTACKER, cookies={"session": token}) as client:
        stop = await client.post("/autopilot/stop")
        risk = await client.post("/settings/risk", data={"max_open_positions": "12"})
        mode = await client.post("/settings/mode", data={"mode": "live"})
    assert stop.status_code == 303 and harness.actions.stop.await_count == 1
    assert risk.status_code == 303 and harness.save_risk.call_count == 1
    assert mode.status_code == 409  # trading mode is never changeable from the API


@pytest.mark.parametrize("token", ["expired", "unknown-random-token", ""])
async def test_invalid_or_expired_sessions_are_rejected(harness, token):
    cookie = _session_cookie(expired=True) if token == "expired" else token
    async with harness.client(ATTACKER, cookies={"session": cookie}) as client:
        for method, path, form, headers in PRIVILEGED:
            response = await _call(client, method, path, form, headers)
            assert response.status_code == 401, path
    assert harness.untouched()


async def test_tick_keeps_same_origin_and_confirmation_checks(harness):
    token = _session_cookie()
    async with harness.client(ATTACKER, cookies={"session": token}) as client:
        cross = await client.post("/autopilot/tick", headers={
            "Origin": "https://evil.example", "X-Tick-Confirmation": "RUN_ONE_LIVE_TICK"})
        unconfirmed = await client.post("/autopilot/tick", headers={"X-Tick-Confirmation": "yes"})
        assert not harness.actions.tick.called
        ok = await client.post("/autopilot/tick", headers={"X-Tick-Confirmation": "RUN_ONE_LIVE_TICK"})
    assert cross.status_code == 403 and unconfirmed.status_code == 400
    assert ok.status_code == 200 and harness.actions.tick.await_count == 1


async def test_tick_uses_only_trusted_proxy_scheme_for_same_origin(harness):
    harness.configure(force_https=True, auth_trusted_proxies=PROXY)
    token = _session_cookie()
    headers = {
        "Origin": "https://bot.test",
        "X-Forwarded-Proto": "https",
        "X-Tick-Confirmation": "RUN_ONE_LIVE_TICK",
    }
    async with harness.client(PROXY, cookies={"session": token}) as client:
        ok = await client.post("/autopilot/tick", headers=headers)
        cross = await client.post("/autopilot/tick", headers={**headers, "Origin": "https://evil.example"})
    async with harness.client(ATTACKER, cookies={"session": token}) as client:
        spoofed = await client.post("/autopilot/tick", headers=headers)
    assert ok.status_code == 200
    assert cross.status_code == 403
    assert spoofed.status_code == 308
    assert harness.actions.tick.await_count == 1


async def test_drawdown_recovery_keeps_its_confirmation(harness):
    token = _session_cookie()
    async with harness.client(ATTACKER, cookies={"session": token}) as client:
        response = await client.post("/autopilot/drawdown-recovery",
                                     data={"confirmation": "yes", "reason": "x"})
    assert response.status_code == 400
    assert not harness.actions.resume_after_drawdown_halt.called


def test_allowlist_bypass_helper_is_gone():
    import app.auth as auth

    assert not hasattr(auth, "ip_is_allowlisted")
    assert not hasattr(auth_service, "ip_is_allowlisted")
