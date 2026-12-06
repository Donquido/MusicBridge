from collections.abc import Iterator
from unittest.mock import Mock, call

import httpx
import pytest

from app.providers import spotify

TOKEN = "mock-sensitive-token"


@pytest.fixture
def spotify_http(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[httpx.Client, Mock, Mock]]:
    handler = Mock(side_effect=AssertionError("Unexpected external HTTP request"))
    sleep = Mock()
    monkeypatch.setattr(spotify, "sleep", sleep)
    with httpx.Client(timeout=7, transport=httpx.MockTransport(handler)) as http:
        yield http, handler, sleep


def client(http: httpx.Client, max_retries: int = 3) -> spotify.SpotifyClient:
    return spotify.SpotifyClient(
        "mock-id", "http://127.0.0.1/callback", http, max_retries=max_retries
    )


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (400, "spotify_bad_request"),
        (403, "spotify_access_denied"),
        (404, "spotify_not_found"),
    ],
)
def test_client_errors_are_distinct_and_not_retried(
    spotify_http: tuple[httpx.Client, Mock, Mock], status: int, code: str
) -> None:
    http, handler, sleep = spotify_http
    handler.side_effect = [httpx.Response(status, json={"error": {"message": TOKEN}})]
    with pytest.raises(spotify.SpotifyError) as caught:
        client(http).api_request("GET", "/me", TOKEN)
    assert caught.value.status_code == caught.value.upstream_status == status
    assert caught.value.code == code
    assert TOKEN not in str(caught.value)
    handler.assert_called_once()
    sleep.assert_not_called()


def test_read_retries_transient_network_and_server_errors(
    spotify_http: tuple[httpx.Client, Mock, Mock],
) -> None:
    http, handler, sleep = spotify_http
    handler.side_effect = [
        httpx.ConnectError(TOKEN),
        httpx.ReadTimeout(TOKEN),
        httpx.Response(503),
        httpx.Response(200, json={"account_id": "test-profile"}),
    ]
    assert client(http).profile(TOKEN).account_id == "test-profile"
    assert sleep.call_args_list == [call(1), call(2), call(4)]
    for event in handler.call_args_list:
        request = event.args[0]
        assert request.method == "GET"
        assert str(request.url) == spotify.PROFILE_URL
        assert request.extensions["timeout"] == dict.fromkeys(
            ("connect", "read", "write", "pool"), 7
        )


@pytest.mark.parametrize(
    ("failure", "status", "code"),
    [
        (httpx.ReadTimeout(TOKEN), 504, "spotify_timeout"),
        (None, 502, "spotify_unavailable"),
    ],
)
def test_retry_budget_is_bounded(
    spotify_http: tuple[httpx.Client, Mock, Mock],
    failure: httpx.RequestError | None,
    status: int,
    code: str,
) -> None:
    http, handler, sleep = spotify_http
    handler.side_effect = [failure or httpx.Response(503) for _ in range(3)]
    with pytest.raises(spotify.SpotifyError) as caught:
        client(http, max_retries=2).profile(TOKEN)
    assert caught.value.status_code == status
    assert caught.value.code == code
    assert handler.call_count == 3
    assert sleep.call_args_list == [call(1), call(2)]


def test_non_transient_transport_error_has_no_retry(
    spotify_http: tuple[httpx.Client, Mock, Mock],
) -> None:
    http, handler, sleep = spotify_http
    handler.side_effect = [httpx.LocalProtocolError(TOKEN)]
    with pytest.raises(spotify.SpotifyError, match="spotify_unavailable"):
        client(http).profile(TOKEN)
    handler.assert_called_once()
    sleep.assert_not_called()


def test_short_rate_limit_honors_retry_after(
    spotify_http: tuple[httpx.Client, Mock, Mock],
) -> None:
    http, handler, sleep = spotify_http
    handler.side_effect = [
        httpx.Response(429, headers={"Retry-After": "3"}),
        httpx.Response(200, json={"account_id": "test-profile"}),
    ]
    assert client(http).profile(TOKEN).account_id == "test-profile"
    sleep.assert_called_once_with(3)
    assert handler.call_count == 2


def test_rate_limit_without_usable_header_uses_bounded_backoff(
    spotify_http: tuple[httpx.Client, Mock, Mock],
) -> None:
    http, handler, sleep = spotify_http
    handler.side_effect = [
        httpx.Response(429),
        httpx.Response(429, headers={"Retry-After": "-1"}),
        httpx.Response(429, headers={"Retry-After": "invalid"}),
    ]
    with pytest.raises(spotify.SpotifyError, match="spotify_rate_limited") as caught:
        client(http, max_retries=2).profile(TOKEN)
    assert sleep.call_args_list == [call(1), call(2)]
    assert caught.value.retry_after == 4


@pytest.mark.parametrize(
    ("body", "headers", "code", "retry_after"),
    [
        ({}, {"Retry-After": "120"}, "spotify_rate_limited", 120),
        (
            {"error": {"reason": "QUOTA_EXCEEDED"}},
            {"Retry-After": "2"},
            "spotify_quota_exceeded",
            2,
        ),
        ({"error": {"reason": "QUOTA_EXCEEDED"}}, {}, "spotify_quota_exceeded", None),
    ],
)
def test_long_rate_limit_and_quota_are_returned_to_caller(
    spotify_http: tuple[httpx.Client, Mock, Mock],
    body: dict[str, object],
    headers: dict[str, str],
    code: str,
    retry_after: int | None,
) -> None:
    http, handler, sleep = spotify_http
    handler.side_effect = [httpx.Response(429, headers=headers, json=body)]
    with pytest.raises(spotify.SpotifyError) as caught:
        client(http).profile(TOKEN)
    assert caught.value.code == code
    assert caught.value.status_code == 429
    assert caught.value.retry_after == retry_after
    handler.assert_called_once()
    sleep.assert_not_called()


@pytest.mark.parametrize(
    ("failure", "status", "upstream_status"),
    [
        (httpx.ReadTimeout(TOKEN), 504, None),
        (httpx.WriteError(TOKEN), 502, None),
        (None, 502, 503),
    ],
)
def test_ambiguous_write_outcome_is_signaled_without_replay(
    spotify_http: tuple[httpx.Client, Mock, Mock],
    failure: httpx.RequestError | None,
    status: int,
    upstream_status: int | None,
) -> None:
    http, handler, sleep = spotify_http
    handler.side_effect = [failure or httpx.Response(503)]
    with pytest.raises(spotify.WriteOutcomeUnknown) as caught:
        client(http).api_request("POST", "/test-write", TOKEN, json={"value": "test"})
    assert caught.value.code == "spotify_write_outcome_unknown"
    assert caught.value.status_code == status
    assert caught.value.upstream_status == upstream_status
    handler.assert_called_once()
    sleep.assert_not_called()


@pytest.mark.parametrize(
    ("failure", "code"),
    [(httpx.ConnectTimeout(TOKEN), "spotify_timeout"), (None, "spotify_rate_limited")],
)
def test_known_write_failure_has_no_automatic_retry(
    spotify_http: tuple[httpx.Client, Mock, Mock],
    failure: httpx.RequestError | None,
    code: str,
) -> None:
    http, handler, sleep = spotify_http
    handler.side_effect = [failure or httpx.Response(429, headers={"Retry-After": "2"})]
    with pytest.raises(spotify.SpotifyError) as caught:
        client(http).api_request("PUT", "/test-write", TOKEN)
    assert caught.value.code == code
    assert not isinstance(caught.value, spotify.WriteOutcomeUnknown)
    handler.assert_called_once()
    sleep.assert_not_called()


def test_oauth_post_is_not_replayed_on_server_failure(
    spotify_http: tuple[httpx.Client, Mock, Mock],
) -> None:
    http, handler, sleep = spotify_http
    handler.side_effect = [httpx.Response(503)]
    with pytest.raises(spotify.SpotifyError, match="spotify_unavailable"):
        client(http).exchange_code("mock-code", "mock-verifier")
    handler.assert_called_once()
    sleep.assert_not_called()
