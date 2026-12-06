from collections.abc import Iterator
from pathlib import Path
from time import time
from unittest.mock import Mock, call

import httpx
import pytest
from alembic import command
from alembic.config import Config
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select
from sqlalchemy.orm import Session

from app.database.engine import create_database_engine
from app.database.models import Match, Migration, Playlist, PlaylistItem, Track
from app.database.queries import create_connection
from app.main import create_app
from app.providers import spotify

ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"
ISRC = "USAAA0600001"


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> Mock:
    handler = Mock(side_effect=AssertionError("Unexpected Spotify request"))
    transport = httpx.MockTransport(handler)

    def send(
        _client: httpx.Client, request: httpx.Request, **_kwargs: object
    ) -> httpx.Response:
        return transport.handle_request(request)

    monkeypatch.setattr(httpx.Client, "send", send)
    return handler


@pytest.fixture
def budget(request: pytest.FixtureRequest) -> int:
    return getattr(request, "param", 5)


@pytest.fixture
def api(
    upstream: Mock, budget: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'matches.db'}")
    monkeypatch.setenv("APP_PORT", "8080")
    monkeypatch.setenv("LOG_LEVEL", "INFO")
    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "mock-client")
    monkeypatch.setenv("SPOTIFY_REDIRECT_URI", "")
    monkeypatch.setenv("ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("MATCH_MAX_SEARCH_ATTEMPTS", str(budget))
    monkeypatch.setenv("HTTP_MAX_RETRIES", "3")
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
            tokens = spotify.Tokens(
                access_token="mock-access",
                refresh_token="mock-refresh",
                expires_at=time() + 3600,
            )
            create_connection(
                session,
                provider="spotify",
                external_user_id="account",
                credentials=tokens.model_dump_json().encode(),
            )
    finally:
        engine.dispose()
    with TestClient(create_app()) as client:
        yield client


def source_track(source_id: str = "11", **overrides: object) -> Track:
    return Track(
        **{
            "provider": "yandex",
            "source_id": source_id,
            "title": "Numb",
            "artists": ["Linkin Park"],
            "duration_ms": 185_000,
            "album": "Meteora",
            "isrc": ISRC,
            "source_metadata": {"explicit": False},
            **overrides,
        }
    )


def snapshot(api: TestClient, *tracks: Track) -> tuple[int, list[int]]:
    with Session(api.app.state.database_engine) as session, session.begin():
        migration = Migration(
            source_connection_id=1, target_connection_id=2, status="CREATED"
        )
        session.add_all([migration, *tracks])
        session.flush()
        likes = Playlist(
            migration_id=migration.id,
            source_playlist_id="liked_tracks",
            name="Likes",
            status="FETCHED",
        )
        playlist = Playlist(
            migration_id=migration.id,
            source_playlist_id="5",
            name="List",
            status="FETCHED",
        )
        session.add_all([likes, playlist])
        session.flush()
        session.add_all(
            PlaylistItem(playlist_id=likes.id, track_id=track.id, position=position)
            for position, track in enumerate(tracks)
        )
        session.add_all(
            PlaylistItem(
                playlist_id=playlist.id, track_id=tracks[0].id, position=position
            )
            for position in range(2)
        )
        return migration.id, [likes.id, playlist.id]


def wire(track_id: str = "target", **overrides: object) -> dict[str, object]:
    return {
        "id": track_id,
        "uri": f"spotify:track:{track_id}",
        "name": "Numb",
        "artists": [{"name": "Linkin Park"}],
        "duration_ms": 185_000,
        "explicit": False,
        "album": {"name": "Meteora"},
        "external_ids": {"isrc": ISRC},
        "is_playable": True,
        **overrides,
    }


def page(*items: dict[str, object], next_page: str | None = None) -> httpx.Response:
    return httpx.Response(
        200, json={"tracks": {"items": list(items), "next": next_page}}
    )


def results(
    api: TestClient, migration_id: int, playlist_id: int
) -> list[dict[str, object]]:
    return api.get(
        f"/api/migrations/{migration_id}/tracks", params={"playlist_id": playlist_id}
    ).json()["items"]


def test_isrc_stops_early_and_the_same_match_is_reused_after_restart(
    api: TestClient, upstream: Mock
) -> None:
    migration_id, playlists = snapshot(api, source_track())
    upstream.side_effect = [page(wire(), next_page="https://unused.invalid/")]
    url = f"/api/migrations/{migration_id}/start"
    assert api.post(url).json() == {
        "migration_id": migration_id,
        "counts": {"MATCHED": 1},
        "remaining": 0,
        "stopped": None,
    }
    request = upstream.call_args.args[0]
    assert request.method == "GET"
    assert request.url.path == "/v1/search"
    assert dict(request.url.params) == {
        "q": f"isrc:{ISRC}",
        "type": "track",
        "limit": "10",
        "offset": "0",
    }

    (like,) = results(api, migration_id, playlists[0])
    first, second = results(api, migration_id, playlists[1])
    match = like["match"]
    assert match == first["match"] == second["match"]
    assert match["target_track_id"] == "target"
    assert match["search_attempts"] == 1
    assert match["candidates"][0]["url"] == "https://open.spotify.com/track/target"
    assert match["candidates"][0]["criteria"][0]["name"] == "title"
    assert "same_isrc" in match["candidates"][0]["reasons"]
    with TestClient(create_app()) as restarted:
        assert restarted.post(url).json()["counts"] == {"MATCHED": 1}
    upstream.assert_called_once()


def test_explores_original_normalized_and_expanded_queries_in_order(
    api: TestClient, upstream: Mock
) -> None:
    migration_id, playlists = snapshot(
        api, source_track(title="Café (Live)", artists=["Beyoncé"])
    )
    upstream.side_effect = [
        page(),
        page(),
        page(),
        page(wire(name="Café (Live)", artists=[{"name": "Beyoncé"}])),
    ]
    reply = api.post(f"/api/migrations/{migration_id}/start")
    assert reply.json()["counts"] == {"MATCHED": 1}
    assert [entry.args[0].url.params["q"] for entry in upstream.call_args_list] == [
        f"isrc:{ISRC}",
        'track:"Café (Live)" artist:"Beyoncé"',
        'track:"café" artist:"beyoncé"',
        'track:"café" artist:"beyonce"',
    ]
    assert results(api, migration_id, playlists[0])[0]["match"]["search_attempts"] == 4


@pytest.mark.parametrize("budget", [4], indirect=True)
def test_pages_count_against_budget_and_candidates_are_unique_and_capped(
    api: TestClient, upstream: Mock
) -> None:
    migration_id, playlists = snapshot(
        api, source_track(title="numb", artists=["linkin park"], album=None, isrc=None)
    )
    duplicates = [
        wire(f"candidate{i}", external_ids={}, is_playable=None) for i in range(8)
    ]
    upstream.side_effect = [
        page(*duplicates[:4], next_page="https://unused.invalid/"),
        page(),
        page(),
        page(*duplicates, next_page="https://unused.invalid/"),
    ]
    reply = api.post(f"/api/migrations/{migration_id}/start")
    assert reply.json()["counts"] == {"REVIEW_REQUIRED": 1}
    requests = [entry.args[0] for entry in upstream.call_args_list]
    assert [
        (request.url.params["q"], request.url.params["offset"]) for request in requests
    ] == [
        ('track:"numb" artist:"linkin park"', "0"),
        ("numb linkin park", "0"),
        ('track:"numb"', "0"),
        ('track:"numb" artist:"linkin park"', "10"),
    ]
    assert all(request.url.host == "api.spotify.com" for request in requests)
    match = results(api, migration_id, playlists[0])[0]["match"]
    assert match["search_attempts"] == 4
    assert (
        len({candidate["uri"] for candidate in match["candidates"]})
        == len(match["candidates"])
        == 5
    )
    assert "ambiguous_candidates" in match["reasons"]


@pytest.mark.parametrize("budget", [2], indirect=True)
def test_http_retries_use_the_same_budget_and_failed_track_does_not_repeat(
    api: TestClient, upstream: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    sleep = Mock()
    monkeypatch.setattr(spotify, "sleep", sleep)
    migration_id, playlists = snapshot(api, source_track(), source_track("22"))
    upstream.side_effect = [httpx.Response(503), httpx.Response(503)]
    url = f"/api/migrations/{migration_id}/start"
    reply = api.post(url)
    assert reply.json() == {
        "migration_id": migration_id,
        "counts": {"ERROR": 1},
        "remaining": 1,
        "stopped": "spotify_unavailable",
    }
    sleep.assert_has_calls([call(1)])
    assert sleep.call_count == 1 and upstream.call_count == 2
    first, second = results(api, migration_id, playlists[0])
    assert first["match"]["search_attempts"] == 2
    assert first["match"]["error"] == "spotify_unavailable"
    assert second["match"] is None
    upstream.side_effect = [page(wire())]
    assert api.post(url).json()["counts"] == {"MATCHED": 1, "ERROR": 1}
    assert upstream.call_count == 3


@pytest.mark.parametrize("budget", [2], indirect=True)
def test_refresh_replay_counts_as_second_search_but_oauth_does_not(
    api: TestClient, upstream: Mock
) -> None:
    migration_id, playlists = snapshot(api, source_track())
    upstream.side_effect = [
        httpx.Response(401),
        httpx.Response(
            200,
            json={
                "access_token": "new-access",
                "token_type": "Bearer",
                "expires_in": 3600,
            },
        ),
        httpx.Response(200, json={"account_id": "account"}),
        page(wire()),
    ]
    reply = api.post(f"/api/migrations/{migration_id}/start")
    assert reply.json()["counts"] == {"MATCHED": 1}
    requests = [entry.args[0] for entry in upstream.call_args_list]
    assert [request.url.path for request in requests] == [
        "/v1/search",
        "/api/token",
        "/v1/me",
        "/v1/search",
    ]
    assert requests[-1].headers["Authorization"] == "Bearer new-access"
    assert results(api, migration_id, playlists[0])[0]["match"]["search_attempts"] == 2


def test_quota_preserves_partial_candidate_evidence_and_leaves_pending_tracks(
    api: TestClient, upstream: Mock
) -> None:
    migration_id, playlists = snapshot(api, source_track(), source_track("22"))
    upstream.side_effect = [
        page(wire(is_playable=None)),
        httpx.Response(
            429,
            headers={"Retry-After": "120"},
            json={"error": {"reason": "QUOTA_EXCEEDED"}},
        ),
    ]
    reply = api.post(f"/api/migrations/{migration_id}/start")
    assert reply.json()["stopped"] == "spotify_quota_exceeded"
    assert reply.json()["remaining"] == 1
    assert reply.headers["retry-after"] == "120"
    failed, pending = results(api, migration_id, playlists[0])
    assert failed["match"]["status"] == "ERROR"
    assert failed["match"]["candidates"][0]["id"] == "target"
    assert pending["match"] is None
    assert upstream.call_count == 2


def test_empty_metadata_stores_not_found_without_search(
    api: TestClient, upstream: Mock
) -> None:
    migration_id, playlists = snapshot(
        api, source_track(title="", artists=[], isrc=None)
    )
    reply = api.post(f"/api/migrations/{migration_id}/start")
    assert reply.json()["counts"] == {"NOT_FOUND": 1}
    match = results(api, migration_id, playlists[0])[0]["match"]
    assert match["search_attempts"] == 0 and not match["candidates"]
    upstream.assert_not_called()


def test_existing_result_is_retained_and_no_search_runs(
    api: TestClient, upstream: Mock
) -> None:
    migration_id, playlists = snapshot(api, source_track())
    with Session(api.app.state.database_engine) as session, session.begin():
        track_id = session.scalar(select(Track.id))
        session.add(
            Match(
                migration_id=migration_id,
                track_id=track_id,
                status="MATCHED",
                target_track_id="saved",
                manually_selected=True,
            )
        )
    reply = api.post(f"/api/migrations/{migration_id}/start")
    assert reply.json()["counts"] == {"MATCHED": 1}
    match = results(api, migration_id, playlists[0])[0]["match"]
    assert match["target_track_id"] == "saved" and match["manually_selected"] is True
    upstream.assert_not_called()


def test_migration_adds_matches_without_import_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'revision.db'}")
    config = Config(str(ALEMBIC_INI))
    command.upgrade(config, "0002")
    engine = create_database_engine()
    try:
        old_tables = set(inspect(engine).get_table_names())
        command.upgrade(config, "head")
        command.check(config)
        assert set(inspect(engine).get_table_names()) == old_tables | {"matches"}
        command.downgrade(config, "0002")
        assert set(inspect(engine).get_table_names()) == old_tables
    finally:
        engine.dispose()
