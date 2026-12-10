import time
from base64 import urlsafe_b64encode
from collections.abc import Iterator
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from alembic import command
from alembic.config import Config
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api import spotify_auth
from app.database.models import Connection
from app.database.queries import read_credentials
from app.main import create_app
from app.providers import spotify

SCOPES = {
    "user-library-read",
    "user-library-modify",
    "playlist-read-private",
    "playlist-modify-private",
}
CALLBACK = "/api/auth/spotify/callback"
REDIRECT_URI = f"http://127.0.0.1:8080{CALLBACK}"
CODE = "mock-oauth-code"
ACCESS = "mock-access-token"
REFRESH = "mock-refresh-token"
ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> Mock:
    handler = Mock(side_effect=AssertionError("Unexpected external HTTP request"))
    transport = httpx.MockTransport(handler)

    def send(
        _client: httpx.Client, request: httpx.Request, **_kwargs: object
    ) -> httpx.Response:
        return transport.handle_request(request)

    monkeypatch.setattr(httpx.Client, "send", send)
    return handler


@pytest.fixture
def api(
    upstream: Mock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'spotify.db'}")
    monkeypatch.setenv("APP_PORT", "8080")
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "mock-client-id")
    monkeypatch.setenv("SPOTIFY_REDIRECT_URI", "")
    command.upgrade(Config(str(ALEMBIC_INI)), "head")
    with TestClient(create_app(), base_url="http://127.0.0.1:8080") as client:
        yield client


def token_response(**overrides: object) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "access_token": ACCESS,
            "refresh_token": REFRESH,
            "scope": " ".join(sorted(SCOPES)),
            "expires_in": 3600,
            "token_type": "Bearer",
            **overrides,
        },
    )


def profile_response(account_id: str = "account-stable") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "account_id": account_id,
            "id": "public-id",
            "display_name": "Test Spotify",
        },
    )


def start(api: TestClient) -> tuple[httpx.Response, dict[str, list[str]]]:
    response = api.get("/api/auth/spotify", follow_redirects=False)
    assert response.status_code == 302
    return response, parse_qs(urlsplit(response.headers["location"]).query)


def connect(api: TestClient, upstream: Mock) -> int:
    upstream.side_effect = [token_response(), profile_response()]
    _, params = start(api)
    response = api.get(
        CALLBACK,
        params={"state": params["state"][0], "code": CODE},
        follow_redirects=False,
    )
    assert response.status_code == 303
    return api.get(response.headers["location"]).json()[0]["id"]


def saved_tokens(api: TestClient, connection_id: int) -> spotify.Tokens:
    with Session(api.app.state.database_engine) as session:
        connection = session.get(Connection, connection_id)
        assert connection is not None
        return spotify.Tokens.model_validate_json(read_credentials(connection))


def form(request: httpx.Request) -> dict[str, list[str]]:
    return parse_qs(request.content.decode())


def test_pkce_profile_encryption_and_local_disconnect(
    api: TestClient, upstream: Mock, capsys: pytest.CaptureFixture[str]
) -> None:
    upstream.side_effect = [token_response(), profile_response(), profile_response()]
    redirect, params = start(api)
    state = params["state"][0]
    assert redirect.headers["location"].startswith(spotify.AUTHORIZE_URL + "?")
    assert set(params["scope"][0].split()) == SCOPES
    assert params["client_id"] == ["mock-client-id"]
    assert params["response_type"] == ["code"]
    assert params["code_challenge_method"] == ["S256"]
    assert params["redirect_uri"] == [REDIRECT_URI]
    assert "HttpOnly" in redirect.headers["set-cookie"]
    assert "SameSite=lax" in redirect.headers["set-cookie"]

    callback = api.get(
        CALLBACK, params={"state": state, "code": CODE}, follow_redirects=False
    )
    assert callback.status_code == 303
    assert callback.headers["location"] == "/api/connections"
    assert callback.headers["cache-control"] == "no-store"
    assert callback.headers["referrer-policy"] == "no-referrer"
    assert "Max-Age=0" in callback.headers["set-cookie"]

    exchange, profile = [entry.args[0] for entry in upstream.call_args_list]
    assert (exchange.method, str(exchange.url)) == ("POST", spotify.TOKEN_URL)
    assert exchange.headers["content-type"] == "application/x-www-form-urlencoded"
    verifier = form(exchange)["code_verifier"][0]
    assert 43 <= len(verifier) <= 128
    assert params["code_challenge"] == [
        urlsafe_b64encode(sha256(verifier.encode()).digest()).decode().rstrip("=")
    ]
    assert form(exchange) == {
        "grant_type": ["authorization_code"],
        "code": [CODE],
        "redirect_uri": [REDIRECT_URI],
        "client_id": ["mock-client-id"],
        "code_verifier": [verifier],
    }
    assert (profile.method, str(profile.url)) == ("GET", spotify.PROFILE_URL)
    assert profile.headers["authorization"] == f"Bearer {ACCESS}"

    (connection,) = api.get("/api/connections").json()
    assert connection == {
        "id": 1,
        "provider": "spotify",
        "external_user_id": "account-stable",
        "display_name": "Test Spotify",
    }
    profile_result = api.get("/api/connections/1/profile")
    assert profile_result.json() == connection
    assert saved_tokens(api, 1).refresh_token == REFRESH
    with Session(api.app.state.database_engine) as session:
        value = session.scalar(select(Connection.encrypted_credentials))
        assert ACCESS.encode() not in value and REFRESH.encode() not in value
    assert api.delete("/api/connections/1").status_code == 204
    assert api.get("/api/connections").json() == []
    assert api.get("/api/connections/1/profile").status_code == 404
    assert upstream.call_count == 3
    with Session(api.app.state.database_engine) as session:
        assert session.get(Connection, 1) is None
    observed = callback.text + profile_result.text + capsys.readouterr().err
    assert not any(secret in observed for secret in (CODE, ACCESS, REFRESH, verifier))


def test_state_is_bound_to_browser_and_consumed_once(
    api: TestClient, upstream: Mock
) -> None:
    upstream.side_effect = [token_response(), profile_response()]
    _, params = start(api)
    state = params["state"][0]
    for query in (
        {"code": CODE},
        {"code": CODE, "state": "forged"},
        [("code", CODE), ("state", state), ("state", state)],
    ):
        response = api.get(CALLBACK, params=query)
        assert response.status_code == 400
        assert response.json() == {"error": {"code": "spotify_invalid_state"}}

    cookie = api.cookies.get(spotify_auth.STATE_COOKIE)
    api.cookies.clear()
    response = api.get(CALLBACK, params={"code": CODE, "state": state})
    assert response.status_code == 400
    upstream.assert_not_called()
    api.cookies.set(
        spotify_auth.STATE_COOKIE, cookie, domain="127.0.0.1", path=CALLBACK
    )
    assert (
        api.get(
            CALLBACK, params={"code": CODE, "state": state}, follow_redirects=False
        ).status_code
        == 303
    )

    api.cookies.set(
        spotify_auth.STATE_COOKIE, cookie, domain="127.0.0.1", path=CALLBACK
    )
    assert api.get(CALLBACK, params={"code": CODE, "state": state}).status_code == 400
    assert upstream.call_count == 2


def test_expired_state_makes_no_upstream_request(
    api: TestClient, upstream: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(spotify_auth, "monotonic", lambda: 5)
    _, params = start(api)
    monkeypatch.setattr(spotify_auth, "monotonic", lambda: 5 + spotify_auth.STATE_TTL)
    response = api.get(CALLBACK, params={"code": CODE, "state": params["state"][0]})
    assert response.status_code == 400
    upstream.assert_not_called()


def test_denial_consumes_state_without_echoing_provider_error(
    api: TestClient, upstream: Mock
) -> None:
    _, params = start(api)
    query = {"state": params["state"][0], "error": CODE}
    denied = api.get(CALLBACK, params=query)
    assert denied.json() == {"error": {"code": "spotify_authorization_denied"}}
    assert CODE not in denied.text
    assert api.get(CALLBACK, params=query).json() == {
        "error": {"code": "spotify_invalid_state"}
    }
    upstream.assert_not_called()


@pytest.mark.parametrize(
    ("response", "status", "code"),
    [
        (token_response(scope="user-library-read"), 403, "spotify_missing_scopes"),
        (
            httpx.Response(400, json={"error": "invalid_grant"}),
            401,
            "spotify_reauthorize",
        ),
        (httpx.ReadTimeout("private timeout"), 504, "spotify_timeout"),
    ],
)
def test_failed_exchange_does_not_save_credentials(
    api: TestClient,
    upstream: Mock,
    response: httpx.Response | Exception,
    status: int,
    code: str,
) -> None:
    upstream.side_effect = [response]
    _, params = start(api)
    result = api.get(CALLBACK, params={"code": CODE, "state": params["state"][0]})
    assert result.status_code == status
    assert result.json() == {"error": {"code": code}}
    assert api.get("/api/connections").json() == []
    upstream.assert_called_once()


@pytest.mark.parametrize("rotated", [False, True])
def test_refresh_updates_access_and_preserves_or_rotates_refresh_token(
    api: TestClient, upstream: Mock, monkeypatch: pytest.MonkeyPatch, rotated: bool
) -> None:
    connection_id = connect(api, upstream)
    old = saved_tokens(api, connection_id)
    expired_at = old.expires_at + 1
    monkeypatch.setattr(spotify_auth, "time", lambda: expired_at)
    monkeypatch.setattr(spotify, "time", lambda: expired_at)
    payload = {"access_token": "new-access", "expires_in": 3600, "token_type": "Bearer"}
    if rotated:
        payload["refresh_token"] = "new-refresh"
    upstream.reset_mock(side_effect=True)
    upstream.side_effect = [httpx.Response(200, json=payload), profile_response()]
    response = api.get(f"/api/connections/{connection_id}/profile")
    assert response.status_code == 200
    refresh, profile = [entry.args[0] for entry in upstream.call_args_list]
    assert (refresh.method, str(refresh.url)) == ("POST", spotify.TOKEN_URL)
    assert form(refresh) == {
        "grant_type": ["refresh_token"],
        "refresh_token": [REFRESH],
        "client_id": ["mock-client-id"],
    }
    assert profile.headers["authorization"] == "Bearer new-access"
    saved = saved_tokens(api, connection_id)
    assert saved.access_token == "new-access"
    assert saved.expires_at == expired_at + 3600
    assert saved.refresh_token == ("new-refresh" if rotated else REFRESH)


@pytest.mark.parametrize("invalid_grant", [False, True])
def test_refresh_on_401_is_attempted_once(
    api: TestClient, upstream: Mock, invalid_grant: bool
) -> None:
    connection_id = connect(api, upstream)
    upstream.reset_mock(side_effect=True)
    unauthorized = httpx.Response(401)
    downstream = (
        [httpx.Response(400, json={"error": "invalid_grant"})]
        if invalid_grant
        else [token_response(access_token="new-access"), httpx.Response(401)]
    )
    upstream.side_effect = [unauthorized, *downstream]
    result = api.get(f"/api/connections/{connection_id}/profile")
    assert result.status_code == 401
    assert result.json() == {"error": {"code": "spotify_reauthorize"}}
    assert [entry.args[0].method for entry in upstream.call_args_list] == (
        ["GET", "POST"] if invalid_grant else ["GET", "POST", "GET"]
    )


def test_different_account_after_refresh_does_not_replace_credentials(
    api: TestClient, upstream: Mock
) -> None:
    connection_id = connect(api, upstream)
    old = saved_tokens(api, connection_id)
    upstream.side_effect = [
        httpx.Response(401),
        token_response(access_token="new-access", refresh_token="new-refresh"),
        profile_response("different-account"),
    ]
    assert api.get(f"/api/connections/{connection_id}/profile").status_code == 401
    assert saved_tokens(api, connection_id) == old


def test_disabling_spotify_leaves_other_routes_available(
    api: TestClient, upstream: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "")
    with TestClient(create_app()) as disabled:
        assert disabled.get("/health").status_code == 200
        assert disabled.get("/api/auth/spotify").json() == {
            "error": {"code": "spotify_not_configured"}
        }
        dashboard = disabled.get(
            "/api/auth/spotify?return_to=dashboard", follow_redirects=False
        )
        assert dashboard.status_code == 302
        assert dashboard.headers["location"] == (
            "http://127.0.0.1:5173/?spotify_error=spotify_not_configured"
        )
        embedded = disabled.get(
            "/api/auth/spotify?return_to=app", follow_redirects=False
        )
        assert embedded.status_code == 302
        assert embedded.headers["location"] == "/?spotify_error=spotify_not_configured"
    upstream.assert_not_called()


def test_profile_uses_persisted_tokens_after_restart(
    api: TestClient, upstream: Mock
) -> None:
    connection_id = connect(api, upstream)
    assert saved_tokens(api, connection_id).expires_at > time.time()
    upstream.side_effect = [profile_response()]
    with TestClient(create_app()) as restarted:
        response = restarted.get(f"/api/connections/{connection_id}/profile")
    assert response.status_code == 200
    assert upstream.call_args.args[0].headers["authorization"] == f"Bearer {ACCESS}"


@pytest.mark.parametrize(
    ("payload", "expected_code"),
    [
        ({"error": {"reason": "QUOTA_EXCEEDED"}}, "spotify_quota_exceeded"),
        ({"error": {"message": "Temporary limit"}}, "spotify_rate_limited"),
    ],
)
def test_profile_reports_retry_after_to_api_caller(
    api: TestClient, upstream: Mock, payload: dict[str, object], expected_code: str
) -> None:
    connection_id = connect(api, upstream)
    upstream.reset_mock(side_effect=True)
    upstream.side_effect = [
        httpx.Response(429, headers={"Retry-After": "120"}, json=payload)
    ]
    response = api.get(f"/api/connections/{connection_id}/profile")
    assert response.status_code == 429
    assert response.json() == {"error": {"code": expected_code}}
    assert response.headers["retry-after"] == "120"
    upstream.assert_called_once()


def test_profile_uses_timeout_and_retry_budget_from_environment(
    api: TestClient, upstream: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    connection_id = connect(api, upstream)
    upstream.reset_mock(side_effect=True)
    upstream.side_effect = [httpx.Response(503)]
    monkeypatch.setenv("HTTP_TIMEOUT", "7.5")
    monkeypatch.setenv("HTTP_MAX_RETRIES", "0")

    with TestClient(create_app()) as configured:
        response = configured.get(f"/api/connections/{connection_id}/profile")

    assert response.status_code == 502
    assert response.json() == {"error": {"code": "spotify_unavailable"}}
    upstream.assert_called_once()
    request = upstream.call_args.args[0]
    assert request.extensions["timeout"]["read"] == 7.5


@pytest.mark.parametrize(
    ("return_to", "location"),
    [
        ("dashboard", "http://127.0.0.1:5173/?spotify=connected"),
        ("app", "/?spotify=connected"),
    ],
)
def test_dashboard_return_is_bound_to_consumed_oauth_state(
    api: TestClient, upstream: Mock, return_to: str, location: str
) -> None:
    assert (
        api.get(
            "/api/auth/spotify?return_to=https://example.com", follow_redirects=False
        ).status_code
        == 422
    )
    started = api.get(
        "/api/auth/spotify", params={"return_to": return_to}, follow_redirects=False
    )
    state = parse_qs(urlsplit(started.headers["location"]).query)["state"][0]
    upstream.side_effect = [token_response(), profile_response()]
    result = api.get(
        CALLBACK,
        params={"state": state, "code": CODE, "return_to": "https://example.com"},
        follow_redirects=False,
    )
    assert result.status_code == 303
    assert result.headers["location"] == location
    assert result.headers["cache-control"] == "no-store"
    assert api.get("/api/connections").json()[0]["provider"] == "spotify"
    assert upstream.call_count == 2


def test_preview_oauth_denial_returns_a_safe_error_to_the_interface(
    api: TestClient, upstream: Mock
) -> None:
    started = api.get("/api/auth/spotify?return_to=preview", follow_redirects=False)
    state = parse_qs(urlsplit(started.headers["location"]).query)["state"][0]
    result = api.get(
        CALLBACK, params={"state": state, "error": CODE}, follow_redirects=False
    )
    assert result.status_code == 303
    assert (
        result.headers["location"]
        == "http://127.0.0.1:4173/?spotify_error=spotify_authorization_denied"
    )
    assert CODE not in result.headers["location"]
    upstream.assert_not_called()
