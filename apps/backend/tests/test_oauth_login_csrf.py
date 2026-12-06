from __future__ import annotations

from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.main import create_app
from app.services.oauth import oauth_state_cookie_matches, oauth_state_cookie_value


def line_settings(*, cookie_secure: bool = False) -> Settings:
    return Settings(
        _env_file=None,
        app_env="test",
        mongodb_uri="mongodb://localhost:27017",
        jwt_secret="test-secret-0123456789abcdef0123456789",
        cookie_secure=cookie_secure,
        line_enabled=True,
        line_channel_secret="line-channel-secret-value-0123456789",
        line_channel_access_token="line-access-token-value-0123456789",
        line_login_channel_id="1234567890",
        line_login_channel_secret="line-login-secret-value-0123456789",
        line_redirect_uri="http://localhost:8000/api/v1/auth/line/callback",
    )


class FakeOAuthStates:
    def __init__(self) -> None:
        self.stored: dict[str, str | None] | None = None
        self.consume_calls = 0

    async def store(
        self,
        *,
        state: str,
        nonce: str,
        origin: str,
        chat_user_id: str | None,
    ) -> None:
        self.stored = {
            "state": state,
            "nonce": nonce,
            "origin": origin,
            "chatUserId": chat_user_id,
        }

    async def consume(self, state: str) -> dict[str, str | None] | None:
        self.consume_calls += 1
        if self.stored is None or self.stored["state"] != state:
            return None
        data = {
            "nonce": self.stored["nonce"],
            "origin": self.stored["origin"],
            "chatUserId": self.stored["chatUserId"],
        }
        self.stored = None
        return data


class FakeLineOAuth:
    def __init__(self) -> None:
        self.exchanged = False

    def authorization_url(self, *, state: str, nonce: str) -> str:
        return f"https://access.line.me/oauth2/v2.1/authorize?state={state}&nonce={nonce}"

    async def exchange_and_verify(self, *, code: str, nonce: str) -> dict[str, str]:
        del code, nonce
        self.exchanged = True
        return {"sub": "U-user", "name": "Test User"}


class FakeUsers:
    async def upsert_line_user(self, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(id="user-1")


class FakeSessions:
    async def issue(self, user_id: str) -> tuple[str, str]:
        del user_id
        return ("access-token", "refresh-token")


def build_app(settings: Settings, states: FakeOAuthStates, oauth: FakeLineOAuth):
    app = create_app(settings, initialize_clients=False)
    app.state.oauth_states = states
    app.state.line_oauth = oauth
    app.state.users = FakeUsers()
    app.state.auth_sessions = FakeSessions()
    return app


def _state_from(location: str) -> str:
    return parse_qs(urlparse(location).query)["state"][0]


def test_oauth_state_cookie_matches_only_the_issued_state() -> None:
    state = "issued-state"
    assert oauth_state_cookie_matches(oauth_state_cookie_value(state), state)
    assert not oauth_state_cookie_matches(None, state)
    assert not oauth_state_cookie_matches("short", state)
    assert not oauth_state_cookie_matches(oauth_state_cookie_value("other-state"), state)


@pytest.mark.asyncio
async def test_line_login_rejects_a_callback_from_another_browser() -> None:
    settings = line_settings()
    states = FakeOAuthStates()
    oauth = FakeLineOAuth()
    app = build_app(settings, states, oauth)

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://localhost:8000",
    ) as browser:
        started = await browser.get("/api/v1/auth/line", follow_redirects=False)
        assert started.status_code == 307
        state = _state_from(started.headers["location"])
        cookie = started.headers["set-cookie"]
        assert cookie.startswith(f"line_oauth_state={oauth_state_cookie_value(state)}")
        assert "HttpOnly" in cookie
        assert "samesite=lax" in cookie.lower()
        assert "Secure" not in cookie
        assert "Max-Age=600" in cookie

        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://localhost:8000",
        ) as other_browser:
            rejected = await other_browser.get(
                "/api/v1/auth/line/callback",
                params={"code": "stolen-code", "state": state},
            )

        assert rejected.status_code == 400
        assert rejected.json()["detail"] == "Invalid or expired OAuth state"
        assert oauth.exchanged is False
        assert states.consume_calls == 0
        assert states.stored is not None

        completed = await browser.get(
            "/api/v1/auth/line/callback",
            params={"code": "real-code", "state": state},
            follow_redirects=False,
        )

    assert completed.status_code == 302
    assert completed.headers["location"].endswith("/callback")
    assert oauth.exchanged is True
    assert states.consume_calls == 1
    cleared = [
        value
        for value in completed.headers.get_list("set-cookie")
        if value.startswith("line_oauth_state=")
    ]
    assert cleared
    assert "Max-Age=0" in cleared[0]


@pytest.mark.asyncio
async def test_line_callback_rejects_a_state_cookie_from_a_different_login() -> None:
    settings = line_settings(cookie_secure=True)
    states = FakeOAuthStates()
    oauth = FakeLineOAuth()
    app = build_app(settings, states, oauth)

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://localhost:8000",
    ) as browser:
        started = await browser.get("/api/v1/auth/line", follow_redirects=False)
        assert "Secure" in started.headers["set-cookie"]
        state = _state_from(started.headers["location"])
        browser.cookies.set(
            "line_oauth_state",
            oauth_state_cookie_value("different-login"),
            path="/api/v1/auth/line",
        )
        rejected = await browser.get(
            "/api/v1/auth/line/callback",
            params={"code": "code", "state": state},
        )

    assert rejected.status_code == 400
    assert oauth.exchanged is False
    assert states.consume_calls == 0
