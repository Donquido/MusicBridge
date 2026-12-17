import json
from collections.abc import Iterator
from pathlib import Path
from time import time
from unittest.mock import Mock

import httpx
import pytest
from alembic import command
from alembic.config import Config
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.database.engine import create_database_engine
from app.database.models import Connection
from app.database.queries import create_connection, read_credentials
from app.main import create_app
from app.providers.spotify import SCOPES, Tokens

PROBE = "/api/diagnostics/read-probe"
IDS = {"yandex_connection_id": 1, "spotify_connection_id": 2}
ISRC_EMBEDDED = "USAAA0600001"
ISRC_LOOKUP = "GBBBB0600002"
SDK_HOST = "https://api.music.yandex.net"
API_HOST = "https://api.spotify.com"
ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"


@pytest.fixture
def yandex_http(monkeypatch: pytest.MonkeyPatch) -> Mock:
    handler = Mock(side_effect=AssertionError("Unexpected Yandex request"))
    monkeypatch.setattr("requests.request", handler)
    return handler


@pytest.fixture
def spotify_http(monkeypatch: pytest.MonkeyPatch) -> Mock:
    handler = Mock(side_effect=AssertionError("Unexpected Spotify request"))
    transport = httpx.MockTransport(handler)

    def send(
        _client: httpx.Client, request: httpx.Request, **_kwargs: object
    ) -> httpx.Response:
        return transport.handle_request(request)

    monkeypatch.setattr(httpx.Client, "send", send)
    return handler


@pytest.fixture
def api(
    yandex_http: Mock,
    spotify_http: Mock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[TestClient]:
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'probe.db'}")
    monkeypatch.setenv("APP_PORT", "8080")
    monkeypatch.setenv("LOG_LEVEL", "INFO")
    monkeypatch.setenv("ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "mock-client")
    monkeypatch.setenv("SPOTIFY_REDIRECT_URI", "")
    monkeypatch.setenv("HTTP_MAX_RETRIES", "0")
    command.upgrade(Config(str(ALEMBIC_INI)), "head")
    engine = create_database_engine()
    try:
        with Session(engine) as session, session.begin():
            create_connection(
                session,
                provider="yandex",
                external_user_id="123",
                credentials=b"mock-yandex",
            )
            session.flush()
            tokens = Tokens(
                access_token="mock-access",
                refresh_token="mock-refresh",
                expires_at=time() + 3600,
            )
            create_connection(
                session,
                provider="spotify",
                external_user_id="stable-account",
                credentials=tokens.model_dump_json().encode(),
            )
    finally:
        engine.dispose()

    with TestClient(create_app()) as client:
        yield client


def sdk_response(result: object) -> Mock:
    return Mock(status_code=200, content=json.dumps({"result": result}).encode())


def yandex_track(
    source_id: str, title: str, isrc: str | None = None
) -> dict[str, object]:
    return {
        "id": source_id,
        "title": title,
        "artists": [{"id": 5, "name": "Artist"}],
        "durationMs": 180000,
        "isrc": isrc,
    }


def short_track(
    source_id: str, track: dict[str, object] | None = None
) -> dict[str, object]:
    return {"id": source_id, "timestamp": "2026-12-06T00:00:00Z", "track": track}


def profile() -> httpx.Response:
    return httpx.Response(
        200, json={"account_id": "stable-account", "display_name": "Test"}
    )


def candidate(track_id: str, isrc: str | None = None) -> dict[str, object]:
    return {
        "id": track_id,
        "name": "Candidate",
        "uri": f"spotify:track:{track_id}",
        "external_ids": {"isrc": isrc} if isrc else {},
        "external_urls": {"spotify": f"https://open.spotify.com/track/{track_id}"},
        "artists": [{"name": "Artist"}],
        "duration_ms": 180000,
    }


def result(*candidates: dict[str, object]) -> httpx.Response:
    return httpx.Response(200, json={"tracks": {"items": list(candidates)}})


def test_likes_probe_compares_isrc_and_exercises_spotify_read_contract(
    api: TestClient, yandex_http: Mock, spotify_http: Mock
) -> None:
    yandex_http.side_effect = [
        sdk_response(
            {
                "library": {
                    "revision": 1,
                    "tracks": [
                        short_track(
                            "11",
                            {
                                **yandex_track("11", "Embedded", ISRC_EMBEDDED),
                                "explicit": False,
                            },
                        ),
                        short_track("11"),
                        short_track("22"),
                        short_track("33"),
                        short_track("44"),
                        short_track("55"),
                    ],
                }
            }
        ),
        sdk_response(
            [
                yandex_track("33", "Text only"),
                {
                    **yandex_track("22", "Lookup", ISRC_LOOKUP),
                    "contentWarning": "explicit",
                },
            ]
        ),
    ]
    spotify_http.side_effect = [
        profile(),
        httpx.Response(
            200,
            json={
                "items": [
                    {"id": "Private7", "name": "Private", "public": False},
                    {"id": "Public8", "name": "Public", "public": True},
                ],
                "next": None,
            },
        ),
        httpx.Response(
            200,
            json={
                "total": 2,
                "items": [{"item": candidate("PlaylistTrack")}, {"item": None}],
            },
        ),
        result(candidate("SameISRC", ISRC_EMBEDDED)),
        result(candidate("WithoutExternalID")),
        result(candidate("TitleFallback")),
        result(),
        httpx.Response(200, json=[True, False, False, True]),
    ]

    response = api.get(
        PROBE,
        params={
            **IDS,
            "sample_size": 4,
            "search_limit": 3,
            "spotify_playlist_id": "Private7",
        },
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    output = response.json()
    source = output["yandex"]
    assert source["library_version"]
    assert source["sample_count"] == 4
    fields = source["recording_fields"]
    assert fields["collection"]["explicit"] == {"count": 1, "percent": 25}
    assert fields["full"]["content_warning"] == {"count": 1, "percent": 33.33}
    assert source["isrc_in_collection"] == {"count": 1, "percent": 25}
    assert source["metadata_lookup_count"] == 3
    assert source["metadata_found_count"] == 2
    assert source["isrc_after_lookup"] == {"count": 2, "percent": 50}
    assert [track["source_id"] for track in source["tracks"]] == [
        "11",
        "22",
        "33",
        "44",
    ]
    assert source["tracks"][1]["lookup_isrc"] == ISRC_LOOKUP

    target = output["spotify"]
    assert target["profile"]["account_id"] == "stable-account"
    assert [playlist["id"] for playlist in target["private_playlists_first_page"]] == [
        "Private7"
    ]
    assert target["playlist_preview"]["total"] == 2
    assert target["playlist_preview"]["items"][1] is None
    assert [check["http_status"] for check in target["checks"]] == [200] * 8
    first, second, third = target["searches"]
    assert [query["mode"] for query in first["queries"]] == ["isrc"]
    assert first["queries"][0]["candidates"][0]["external_ids_isrc"] == ISRC_EMBEDDED
    assert [query["mode"] for query in second["queries"]] == ["isrc", "text"]
    assert second["queries"][0]["candidates"][0]["external_ids_isrc"] is None
    assert third["queries"][0]["candidates"] == []
    assert target["library_contains"] == {
        "spotify:track:SameISRC": True,
        "spotify:track:WithoutExternalID": False,
        "spotify:track:TitleFallback": False,
        "spotify:track:PlaylistTrack": True,
    }

    assert [call.args for call in yandex_http.call_args_list] == [
        ("GET", f"{SDK_HOST}/users/123/likes/tracks"),
        ("POST", f"{SDK_HOST}/tracks"),
    ]
    assert yandex_http.call_args.kwargs["data"]["track-ids"] == ["22", "33", "44"]
    requests = [call.args[0] for call in spotify_http.call_args_list]
    assert all(
        request.method == "GET" and str(request.url).startswith(API_HOST)
        for request in requests
    )
    assert [request.url.path for request in requests] == [
        "/v1/me",
        "/v1/me/playlists",
        "/v1/playlists/Private7/items",
        "/v1/search",
        "/v1/search",
        "/v1/search",
        "/v1/search",
        "/v1/me/library/contains",
    ]
    assert [request.url.params["q"] for request in requests[3:7]] == [
        f"isrc:{ISRC_EMBEDDED}",
        f"isrc:{ISRC_LOOKUP}",
        'track:"Lookup" artist:"Artist"',
        'track:"Text only" artist:"Artist"',
    ]


def test_private_playlist_failure_is_reported_and_quota_stops_search(
    api: TestClient, yandex_http: Mock, spotify_http: Mock
) -> None:
    yandex_http.side_effect = [
        sdk_response(
            {
                "kind": 7,
                "cover": None,
                "tracks": [
                    short_track("11", yandex_track("11", "First", ISRC_EMBEDDED)),
                    short_track("22", yandex_track("22", "Second", ISRC_LOOKUP)),
                ],
            }
        )
    ]
    spotify_http.side_effect = [
        profile(),
        httpx.Response(200, json={"items": []}),
        httpx.Response(403),
        httpx.Response(429, json={"error": {"reason": "QUOTA_EXCEEDED"}}),
    ]
    response = api.get(
        PROBE,
        params={**IDS, "yandex_collection_id": "7", "spotify_playlist_id": "Private7"},
    )
    assert response.status_code == 200
    output = response.json()
    assert output["yandex"]["isrc_after_lookup"]["percent"] == 100
    assert output["yandex"]["metadata_lookup_count"] == 0
    target = output["spotify"]
    assert target["playlist_preview"] is None
    assert target["stopped"] is True
    assert target["library_contains"] is None
    assert target["checks"][-2]["http_status"] == 403
    assert target["checks"][-1] == {
        "name": "search_isrc:11",
        "http_status": 429,
        "error": "spotify_quota_exceeded",
        "retry_after": None,
    }
    assert len(target["searches"]) == 1
    assert spotify_http.call_count == 4
    assert yandex_http.call_args.args == ("GET", f"{SDK_HOST}/users/123/playlists/7")


def test_read_probe_reuses_refresh_for_unauthorized_spotify_reads(
    api: TestClient, yandex_http: Mock, spotify_http: Mock
) -> None:
    yandex_http.side_effect = [
        sdk_response({"library": {"revision": 1, "tracks": []}}),
    ]
    spotify_http.side_effect = [
        profile(),
        httpx.Response(401),
        httpx.Response(
            200,
            json={
                "access_token": "rotated-access",
                "refresh_token": "rotated-refresh",
                "scope": " ".join(SCOPES),
                "expires_in": 3600,
                "token_type": "Bearer",
            },
        ),
        profile(),
        httpx.Response(200, json={"items": []}),
    ]
    response = api.get(PROBE, params=IDS)
    assert response.status_code == 200
    assert response.json()["yandex"]["isrc_after_lookup"] == {
        "count": 0,
        "percent": None,
    }
    requests = [call.args[0] for call in spotify_http.call_args_list]
    assert [request.method for request in requests] == [
        "GET",
        "GET",
        "POST",
        "GET",
        "GET",
    ]
    assert requests[2].url.path == "/api/token"
    assert requests[-1].url.path == "/v1/me/playlists"
    assert requests[-1].headers["Authorization"] == "Bearer rotated-access"
    with Session(api.app.state.database_engine) as session:
        record = session.get(Connection, 2)
        assert record is not None
        assert (
            Tokens.model_validate_json(read_credentials(record)).refresh_token
            == "rotated-refresh"
        )


def test_rejects_limits_before_any_remote_reads(
    api: TestClient, yandex_http: Mock, spotify_http: Mock
) -> None:
    for params in (
        {"sample_size": 101},
        {"search_limit": 51},
        {"spotify_playlist_id": "abc/def"},
    ):
        assert api.get(PROBE, params={**IDS, **params}).status_code == 422
    yandex_http.assert_not_called()
    spotify_http.assert_not_called()


def test_yandex_hydration_uses_batches_for_larger_samples(
    api: TestClient, yandex_http: Mock, spotify_http: Mock
) -> None:
    yandex_http.side_effect = [
        sdk_response(
            {
                "library": {
                    "revision": 1,
                    "tracks": [short_track(str(i)) for i in range(1, 53)],
                }
            }
        ),
        sdk_response([]),
        sdk_response([yandex_track("52", "Fetched", ISRC_LOOKUP)]),
    ]
    spotify_http.side_effect = [
        profile(),
        httpx.Response(200, json={"items": []}),
        result(),
        result(),
    ]
    response = api.get(PROBE, params={**IDS, "sample_size": 52, "search_limit": 1})
    assert response.status_code == 200
    source = response.json()["yandex"]
    assert source["sample_count"] == source["metadata_lookup_count"] == 52
    assert source["isrc_after_lookup"] == {"count": 1, "percent": 1.92}
    assert [
        len(call.kwargs["data"]["track-ids"]) for call in yandex_http.call_args_list[1:]
    ] == [50, 2]
    assert (
        spotify_http.call_args_list[-2].args[0].url.params["q"] == f"isrc:{ISRC_LOOKUP}"
    )
