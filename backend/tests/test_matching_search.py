import os
import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from itertools import pairwise
from pathlib import Path
from threading import Barrier, Event
from time import monotonic, sleep, time
from unittest.mock import Mock, call

import httpx
import pytest
from alembic import command
from alembic.config import Config
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import MetaData, Table, event, inspect, select
from sqlalchemy.orm import Session

from app.database.engine import create_database_engine
from app.database.models import (
    Match,
    MatchCache,
    Migration,
    Playlist,
    PlaylistItem,
    SearchQueue,
    Track,
)
from app.database.queries import create_connection
from app.main import create_app
from app.providers import spotify, yandex
from app.services.source_snapshot import _apply_metadata
from quality.audit import compare
from quality.rehearse import rehearse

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
    api: TestClient, upstream: Mock, wait_for_migration
) -> None:
    migration_id, playlists = snapshot(api, source_track())
    upstream.side_effect = [page(wire(), next_page="https://unused.invalid/")]
    url = f"/api/migrations/{migration_id}/start"
    assert api.post(url).status_code == 202
    state = wait_for_migration(api, migration_id, "AWAITING_REVIEW")
    assert state["counts"] == {"MATCHED": 1}
    assert state["remaining"] == 0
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


def test_stops_search_if_only_the_explicit_flag_needs_review(
    api: TestClient, upstream: Mock, wait_for_migration
) -> None:
    migration_id, playlists = snapshot(api, source_track(isrc=None, source_metadata={}))
    upstream.side_effect = [
        page(
            wire(explicit=True, external_ids={}),
            next_page="https://unused.invalid/",
        )
    ]

    assert api.post(f"/api/migrations/{migration_id}/start").status_code == 202
    state = wait_for_migration(api, migration_id, "AWAITING_REVIEW")

    assert state["counts"] == {"REVIEW_REQUIRED": 1}
    (item,) = results(api, migration_id, playlists[0])
    match = item["match"]
    assert match["target_track_id"] is None
    assert match["reasons"] == ["explicit_unknown"]
    assert match["candidates"][0]["id"] == "target"
    assert match["search_attempts"] == 1
    upstream.assert_called_once()


@pytest.mark.parametrize("budget", [2], indirect=True)
@pytest.mark.parametrize(
    ("source_metadata", "candidates", "reason"),
    [
        (
            {},
            [wire(explicit=True, external_ids={}, album={"name": "Other Album"})],
            "below_auto_threshold",
        ),
        (
            {},
            [
                wire(explicit=True, external_ids={}),
                wire("alternate", explicit=True, external_ids={}),
            ],
            "ambiguous_candidates",
        ),
        (
            {"explicit": False},
            [wire(explicit=True, external_ids={})],
            "version_conflict",
        ),
        (
            {},
            [wire(explicit=True, external_ids={}, is_playable=None)],
            "availability_unknown",
        ),
    ],
)
def test_continues_search_if_explicit_is_not_the_only_reason_for_review(
    api: TestClient,
    upstream: Mock,
    wait_for_migration,
    source_metadata: dict[str, bool],
    candidates: list[dict[str, object]],
    reason: str,
) -> None:
    migration_id, playlists = snapshot(
        api, source_track(isrc=None, source_metadata=source_metadata)
    )
    upstream.side_effect = [page(*candidates), page()]

    assert api.post(f"/api/migrations/{migration_id}/start").status_code == 202
    state = wait_for_migration(api, migration_id, "AWAITING_REVIEW")

    assert state["counts"] == {"REVIEW_REQUIRED": 1}
    (item,) = results(api, migration_id, playlists[0])
    match = item["match"]
    assert reason in match["reasons"]
    assert match["search_attempts"] == upstream.call_count == 2


def test_explores_original_normalized_and_expanded_queries_in_order(
    api: TestClient, upstream: Mock, wait_for_migration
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
    assert api.post(f"/api/migrations/{migration_id}/start").status_code == 202
    state = wait_for_migration(api, migration_id, "AWAITING_REVIEW")
    assert state["counts"] == {"MATCHED": 1}
    assert [entry.args[0].url.params["q"] for entry in upstream.call_args_list] == [
        f"isrc:{ISRC}",
        'track:"Café (Live)" artist:"Beyoncé"',
        'track:"café" artist:"beyoncé"',
        'track:"café" artist:"beyonce"',
    ]
    assert results(api, migration_id, playlists[0])[0]["match"]["search_attempts"] == 4


@pytest.mark.parametrize("budget", [4], indirect=True)
def test_pages_count_against_budget_and_candidates_are_unique_and_capped(
    api: TestClient, upstream: Mock, wait_for_migration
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
    assert api.post(f"/api/migrations/{migration_id}/start").status_code == 202
    state = wait_for_migration(api, migration_id, "AWAITING_REVIEW")
    assert state["counts"] == {"REVIEW_REQUIRED": 1}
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
def test_http_retries_use_the_same_budget_and_explicit_retry_repeats_error(
    api: TestClient, upstream: Mock, monkeypatch: pytest.MonkeyPatch, wait_for_migration
) -> None:
    sleep = Mock()
    monkeypatch.setattr(spotify, "sleep", sleep)
    migration_id, playlists = snapshot(api, source_track(), source_track("22"))
    upstream.side_effect = [httpx.Response(503), httpx.Response(503)]
    url = f"/api/migrations/{migration_id}/start"
    assert api.post(url).status_code == 202
    state = wait_for_migration(api, migration_id, "FAILED")
    assert state["counts"] == {"ERROR": 1}
    assert state["remaining"] == 1
    assert state["error"] == "spotify_unavailable"
    sleep.assert_has_calls([call(1)])
    assert sleep.call_count == 1 and upstream.call_count == 2
    first, second = results(api, migration_id, playlists[0])
    assert first["match"]["search_attempts"] == 2
    assert first["match"]["error"] == "spotify_unavailable"
    assert second["match"] is None
    upstream.side_effect = [page(wire()), page(wire())]
    assert api.post(url).status_code == 409
    assert api.post(f"/api/migrations/{migration_id}/retry").status_code == 202
    assert wait_for_migration(api, migration_id, "AWAITING_REVIEW")["counts"] == {
        "MATCHED": 2
    }
    stats = api.get(f"/api/migrations/{migration_id}/progress").json()["spotify_usage"]
    assert stats["total"] == stats["operations"]["search"] == upstream.call_count == 4
    assert stats["distribution"] == {"1": 1, "3": 1}
    assert stats["retries"] == 1
    assert stats["searches_per_track"] == 2


@pytest.mark.parametrize("budget", [2], indirect=True)
def test_refresh_replay_counts_as_second_search_but_oauth_does_not(
    api: TestClient, upstream: Mock, wait_for_migration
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
    assert api.post(f"/api/migrations/{migration_id}/start").status_code == 202
    state = wait_for_migration(api, migration_id, "AWAITING_REVIEW")
    assert state["counts"] == {"MATCHED": 1}
    requests = [entry.args[0] for entry in upstream.call_args_list]
    assert [request.url.path for request in requests] == [
        "/v1/search",
        "/api/token",
        "/v1/me",
        "/v1/search",
    ]
    path = f"/api/migrations/{migration_id}/progress"
    stats = api.get(path).json()["spotify_usage"]
    assert stats == api.get(path).json()["spotify_usage"]
    assert stats["total"] == upstream.call_count == 4
    assert stats["operations"]["oauth"] == stats["operations"]["search"] == 2
    assert stats["after_refresh"] == 1 and stats["retries"] == 0
    assert (
        stats["positions"] == 3
        and stats["processed_tracks"] == stats["unique_tracks"] == 1
    )
    assert stats["historical_estimate"] is None
    assert stats["distribution"] == {"2": 1}
    assert requests[-1].headers["Authorization"] == "Bearer new-access"
    assert results(api, migration_id, playlists[0])[0]["match"]["search_attempts"] == 2


def test_quota_preserves_partial_candidate_evidence_and_leaves_pending_tracks(
    api: TestClient, upstream: Mock, wait_for_migration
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
    assert api.post(f"/api/migrations/{migration_id}/start").status_code == 202
    state = wait_for_migration(api, migration_id, "WAITING_QUOTA")
    assert state["error"] == "spotify_quota_exceeded"
    assert state["remaining"] == 2
    assert state["resume_at"] is not None
    blocked = api.post(f"/api/migrations/{migration_id}/resume")
    assert blocked.status_code == 409
    assert 115 <= int(blocked.headers["retry-after"]) <= 120
    failed, pending = results(api, migration_id, playlists[0])
    assert failed["match"]["status"] == "ERROR"
    assert failed["match"]["candidates"][0]["id"] == "target"
    assert pending["match"] is None
    assert upstream.call_count == 2


def test_empty_metadata_stores_not_found_without_search(
    api: TestClient, upstream: Mock, wait_for_migration
) -> None:
    migration_id, playlists = snapshot(
        api, source_track(title="", artists=[], isrc=None)
    )
    assert api.post(f"/api/migrations/{migration_id}/start").status_code == 202
    state = wait_for_migration(api, migration_id, "AWAITING_REVIEW")
    assert state["counts"] == {"NOT_FOUND": 1}
    match = results(api, migration_id, playlists[0])[0]["match"]
    assert match["search_attempts"] == 0 and not match["candidates"]
    upstream.assert_not_called()


def test_existing_result_is_retained_and_no_search_runs(
    api: TestClient, upstream: Mock, wait_for_migration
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
    assert api.post(f"/api/migrations/{migration_id}/start").status_code == 202
    state = wait_for_migration(api, migration_id, "AWAITING_REVIEW")
    assert state["counts"] == {"MATCHED": 1}
    match = results(api, migration_id, playlists[0])[0]["match"]
    assert match["target_track_id"] == "saved" and match["manually_selected"] is True
    upstream.assert_not_called()


def test_concurrent_starts_reserve_one_job_and_work_continues_after_response(
    api: TestClient, upstream: Mock, wait_for_migration
) -> None:
    jobs = [snapshot(api, source_track(str(i)))[0] for i in (11, 12)]
    reading, release = Event(), Event()
    starting = Barrier(2)

    def serve(_request):
        reading.set()
        assert release.wait(5)
        return page(wire())

    def start(migration_id):
        starting.wait(timeout=5)
        return api.post(f"/api/migrations/{migration_id}/start").status_code

    upstream.side_effect = serve
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            codes = list(pool.map(start, jobs))
        assert sorted(codes) == [202, 409]
        winner = jobs[codes.index(202)]
        assert reading.wait(3)
        assert upstream.call_count == 1
        assert api.post(f"/api/migrations/{winner}/start").status_code == 202
    finally:
        release.set()

    assert wait_for_migration(api, winner, "AWAITING_REVIEW")["counts"] == {
        "MATCHED": 1
    }
    upstream.assert_called_once()


@pytest.mark.parametrize("action", ["pause", "cancel"])
def test_control_stops_before_next_spotify_search(
    api: TestClient, upstream: Mock, wait_for_migration, action: str
) -> None:
    migration_id, playlists = snapshot(api, source_track())
    reading, release = Event(), Event()

    def serve(_request):
        reading.set()
        assert release.wait(5)
        return page()

    url = f"/api/migrations/{migration_id}"
    upstream.side_effect = serve
    try:
        assert api.post(f"{url}/start").status_code == 202
        assert reading.wait(3)
        reply = api.post(f"{url}/{action}")
        assert reply.status_code == 200
        assert (
            reply.json()["status"] == {"pause": "PAUSED", "cancel": "CANCELLED"}[action]
        )
    finally:
        release.set()
    api.app.state.migration_worker.close()
    upstream.assert_called_once()
    assert results(api, migration_id, playlists[0])[0]["match"] is None
    with TestClient(create_app()) as restarted:
        if action == "pause":
            upstream.side_effect = [page(wire())]
            assert restarted.post(f"{url}/resume").status_code == 202
            assert wait_for_migration(restarted, migration_id, "AWAITING_REVIEW")[
                "counts"
            ] == {"MATCHED": 1}
        else:
            assert restarted.post(f"{url}/resume").status_code == 409
            upstream.assert_called_once()


def test_restart_resumes_without_repeating_saved_matches(
    api: TestClient, upstream: Mock, wait_for_migration
) -> None:
    migration_id, playlists = snapshot(
        api, source_track(), source_track("22"), source_track("33")
    )
    second_reading, release = Event(), Event()

    def serve(_request):
        if upstream.call_count == 1:
            return page(wire("first"))
        second_reading.set()
        assert release.wait(5)
        return page(wire("second"))

    upstream.side_effect = serve
    url = f"/api/migrations/{migration_id}"
    worker = api.app.state.migration_worker
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            assert api.post(f"{url}/start").status_code == 202
            assert second_reading.wait(3)
            assert api.get(url).json()["counts"] == {"MATCHED": 1}
            stopping = pool.submit(worker.close)
            assert worker._stop.wait(1)
        finally:
            release.set()
        stopping.result(timeout=3)
    assert upstream.call_count == 2

    upstream.side_effect = [page(wire("third"))]
    with TestClient(create_app()) as restarted:
        paused = restarted.get(url).json()
        assert (paused["status"], paused["phase"], paused["remaining"]) == (
            "PAUSED",
            "MATCHING",
            1,
        )
        assert restarted.post(f"{url}/resume").status_code == 202
        assert wait_for_migration(restarted, migration_id, "AWAITING_REVIEW")[
            "counts"
        ] == {"MATCHED": 3}
        matches = results(restarted, migration_id, playlists[0])
        assert [row["match"]["target_track_id"] for row in matches] == [
            "first",
            "second",
            "third",
        ]
    assert upstream.call_count == 3


def test_quota_without_deadline_survives_restart_until_manual_resume(
    api: TestClient, upstream: Mock, wait_for_migration
) -> None:
    migration_id, playlists = snapshot(api, source_track())
    upstream.side_effect = [
        httpx.Response(429, json={"error": {"reason": "QUOTA_EXCEEDED"}})
    ]
    url = f"/api/migrations/{migration_id}"
    assert api.post(f"{url}/start").status_code == 202
    assert wait_for_migration(api, migration_id, "WAITING_QUOTA")["resume_at"] is None
    api.app.state.migration_worker.close()

    with TestClient(create_app()) as restarted:
        stats = restarted.get(f"{url}/progress").json()["spotify_usage"]
        assert stats["quota_exceeded"] == stats["total"] == 1
        assert stats["rate_limited"] == 0
        assert restarted.get(url).json()["status"] == "WAITING_QUOTA"
        assert restarted.post(f"{url}/start").status_code == 409
        upstream.assert_called_once()
        upstream.side_effect = [page(wire())]
        assert restarted.post(f"{url}/resume").status_code == 202
        assert wait_for_migration(restarted, migration_id, "AWAITING_REVIEW")[
            "counts"
        ] == {"MATCHED": 1}
        assert (
            results(restarted, migration_id, playlists[0])[0]["match"][
                "target_track_id"
            ]
            == "target"
        )
        stats = restarted.get(f"{url}/progress").json()["spotify_usage"]
        assert stats["distribution"] == {"2": 1}
        assert stats["total"] == 2 and stats["quota_exceeded"] == 1
    assert upstream.call_count == 2


@pytest.mark.parametrize("budget", [1], indirect=True)
def test_rate_limit_has_one_automatic_continuation(
    api: TestClient, upstream: Mock, wait_for_migration
) -> None:
    migration_id, _ = snapshot(api, source_track())
    rate_limited = httpx.Response(429, headers={"Retry-After": "0"})
    upstream.side_effect = [rate_limited, rate_limited, page(wire())]
    url = f"/api/migrations/{migration_id}"
    assert api.post(f"{url}/start").status_code == 202
    assert (
        wait_for_migration(api, migration_id, "WAITING_RATE_LIMIT")["error"]
        == "spotify_rate_limited"
    )
    # Check that the bounded automatic continuation was consumed before resuming.
    engine = api.app.state.database_engine
    with Session(engine) as session:
        migration = session.get_one(Migration, migration_id)
        if not migration.rate_limit_retried or migration.status != "WAITING_RATE_LIMIT":
            # The first wait can be visible briefly before the automatic retry.
            deadline = monotonic() + 3
            while not (
                migration.rate_limit_retried
                and migration.status == "WAITING_RATE_LIMIT"
            ):
                assert monotonic() < deadline
                sleep(0.01)
                session.rollback()
                session.refresh(migration)
    assert upstream.call_count == 2
    assert api.post(f"{url}/resume").status_code == 202
    assert wait_for_migration(api, migration_id, "AWAITING_REVIEW")["counts"] == {
        "MATCHED": 1
    }
    stats = api.get(f"{url}/progress").json()["spotify_usage"]
    assert stats["rate_limited"] == 2 and stats["quota_exceeded"] == 0
    assert stats["total"] == upstream.call_count == 3


def test_migration_adds_matches_without_import_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'revision.db'}")
    config = Config(str(ALEMBIC_INI))
    command.upgrade(config, "0002")
    engine = create_database_engine()
    try:
        old_tables = set(inspect(engine).get_table_names())
        command.upgrade(config, "0003")
        assert set(inspect(engine).get_table_names()) == old_tables | {"matches"}
        command.downgrade(config, "0002")
        assert set(inspect(engine).get_table_names()) == old_tables
    finally:
        engine.dispose()


def test_0004_preserves_snapshots_from_0003(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'old.db'}")
    config = Config(str(ALEMBIC_INI))
    command.upgrade(config, "0003")
    engine = create_database_engine()
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "INSERT INTO connections (provider, external_user_id, encrypted_credentials) "
                "VALUES ('yandex', 'y', X'01'), ('spotify', 's', X'02')"
            )
            connection.exec_driver_sql(
                "INSERT INTO migrations (source_connection_id, target_connection_id, status, options) "
                "VALUES (1, 2, 'CREATED', '{}')"
            )
            connection.exec_driver_sql(
                "INSERT INTO playlists (migration_id, source_playlist_id, name, status) "
                "VALUES (1, '5', 'Existing', 'FETCHED')"
            )
        command.upgrade(config, "head")
        command.check(config)
        with Session(engine) as session:
            migration = session.get_one(Migration, 1)
            assert (migration.status, migration.phase) == ("CREATED", "MATCHING")
            playlist = session.get_one(Playlist, 1)
            assert (playlist.name, playlist.status) == ("Existing", "FETCHED")
    finally:
        engine.dispose()


def test_worker_reads_source_and_matches_unique_tracks(
    api: TestClient, upstream: Mock, wait_for_migration, monkeypatch: pytest.MonkeyPatch
) -> None:
    collection = yandex.Collection("liked_tracks", "liked_tracks", "Likes")
    entry = yandex.SourceEntry("11", None, None, None, None)
    fetch = Mock(return_value=yandex.SourceCollection(collection, [entry, entry]))
    metadata = yandex.Track.de_json(
        {
            "id": 11,
            "title": "Numb",
            "artists": [{"id": 1, "name": "Linkin Park"}],
            "duration_ms": 185_000,
            "isrc": ISRC,
        },
        None,
    )
    monkeypatch.setattr(yandex, "read_source_collection", fetch)
    monkeypatch.setattr(
        yandex, "read_source_tracks", Mock(return_value={"11": metadata})
    )
    upstream.side_effect = [page(wire())]

    created = api.post(
        "/api/migrations",
        json={
            "source_connection_id": 1,
            "target_connection_id": 2,
            "include_likes": True,
            "quota_auto_resume": True,
        },
    ).json()
    migration_id = created["id"]
    assert created["status"] == "CREATED"
    fetch.assert_not_called()
    assert api.post(f"/api/migrations/{migration_id}/start").status_code == 202
    state = wait_for_migration(api, migration_id, "AWAITING_REVIEW")
    assert state["options"]["quota_auto_resume"] is True
    assert (
        state["options"]["two_pass"] is True and not state["options"]["defer_extended"]
    )
    assert state["counts"] == {"MATCHED": 1}
    (stored,) = state["collections"]
    first, second = results(api, migration_id, stored["id"])
    assert [first["position"], second["position"]] == [0, 1]
    assert first["match"] == second["match"]
    fetch.assert_called_once()
    upstream.assert_called_once()
    assert upstream.call_args.args[0].method == "GET"


def test_progress_reports_current_track_and_unique_work_while_waiting(
    api: TestClient, upstream: Mock
) -> None:
    migration_id, _ = snapshot(api, source_track(), source_track("22"))
    resume_at = time() + 120
    with api.app.state.migration_worker.write() as session:
        first, current = session.scalars(select(Track.id).order_by(Track.id)).all()
        migration = session.get_one(Migration, migration_id)
        migration.status = "WAITING_RATE_LIMIT"
        migration.resume_at = resume_at
        migration.error_message = "spotify_rate_limited"
        migration.current_track_id = current
        session.add_all(
            [
                Match(migration_id=migration_id, track_id=first, status="MATCHED"),
                Match(
                    migration_id=migration_id,
                    track_id=current,
                    status="ERROR",
                    error_message="spotify_rate_limited",
                ),
            ]
        )

    response = api.get(f"/api/migrations/{migration_id}/progress")
    assert (
        response.status_code == 200 and response.headers["cache-control"] == "no-store"
    )
    body = response.json()
    assert body["status"] == "WAITING_RATE_LIMIT" and body["phase"] == "MATCHING"
    assert body["error"] == "spotify_rate_limited"
    assert datetime.fromisoformat(body["resume_at"]).timestamp() == pytest.approx(
        resume_at, abs=1e-6
    )
    assert body["current_track"] == {"title": "Numb", "artists": ["Linkin Park"]}
    assert (body["processed"], body["total"]) == (1, 2)
    assert body["counts"] == {"ERROR": 1, "MATCHED": 1}
    upstream.assert_not_called()


def test_fetch_progress_counts_positions_and_only_reports_known_total(
    api: TestClient, upstream: Mock
) -> None:
    migration_id, (likes, playlist) = snapshot(api, source_track())
    worker = api.app.state.migration_worker
    with worker.write() as session:
        migration = session.get_one(Migration, migration_id)
        migration.status = "PAUSED"
        migration.phase = "FETCHING"
        session.get_one(Playlist, playlist).source_count = 4

    path = f"/api/migrations/{migration_id}/progress"
    first = api.get(path).json()
    assert (first["processed"], first["total"]) == (3, None)
    with worker.write() as session:
        session.get_one(Playlist, likes).source_count = 1

    next_state = api.get(path).json()
    assert (next_state["processed"], next_state["total"]) == (3, 5)
    assert next_state["current_track"] is None
    assert api.get("/api/migrations/999/progress").status_code == 404
    upstream.assert_not_called()


def test_old_attempts_are_frozen_separately_from_new_searches(
    api: TestClient, upstream: Mock, wait_for_migration
):
    migration_id, _ = snapshot(api, source_track(), source_track("22"))
    config = Config(str(ALEMBIC_INI))
    command.downgrade(config, "0008")
    engine = api.app.state.database_engine
    with Session(engine) as session, session.begin():
        old_matches = Table("matches", MetaData(), autoload_with=engine)
        session.execute(
            old_matches.insert(),
            {
                "migration_id": migration_id,
                "track_id": 1,
                "status": "NOT_FOUND",
                "search_attempts": 5,
                "manually_selected": False,
                "candidates": [],
            },
        )
    command.upgrade(config, "head")
    path = f"/api/migrations/{migration_id}"
    old = api.get(path + "/progress").json()["spotify_usage"]
    assert old["historical_estimate"] == 5 and old["total"] == 0
    assert old["searches_per_track"] is None and old["distribution"] == {}
    with Session(engine) as session, session.begin():
        session.scalar(select(Match)).search_attempts = 1
    upstream.side_effect = [page(wire())]
    assert api.post(path + "/start").status_code == 202
    wait_for_migration(api, migration_id, "AWAITING_REVIEW")
    updated = api.get(path + "/progress").json()["spotify_usage"]
    assert (
        updated["historical_estimate"] == 5
        and updated["total"] == upstream.call_count == 1
    )
    assert updated["distribution"] == {"1": 1}


def test_usage_upgrade_preserves_waiting_snapshot(
    api: TestClient, upstream: Mock, tmp_path: Path
):
    """Synthetic 0008 checkpoint with the same counts as the paused migration."""
    mid, _ = snapshot(api, *(source_track(str(n)) for n in range(2113)))
    config = Config(str(ALEMBIC_INI))
    command.downgrade(config, "0008")
    engine = api.app.state.database_engine
    deadline = time() + 3600
    with Session(engine) as session, session.begin():
        migration = session.get_one(Migration, mid)
        migration.status = "WAITING_QUOTA"
        migration.phase = "MATCHING"
        migration.current_track_id = 988
        migration.error_message = "spotify_quota_exceeded"
        migration.resume_at = deadline
        old_matches = Table("matches", MetaData(), autoload_with=engine)
        rows = []
        track_id = 0
        for status, n, attempts in [
            ("MATCHED", 482, 1),
            ("REVIEW_REQUIRED", 225, 1),
            ("REVIEW_REQUIRED", 185, 5),
            ("REVIEW_REQUIRED", 7, 4),
            ("NOT_FOUND", 87, 5),
            ("NOT_FOUND", 1, 4),
            ("ERROR", 1, 1),
        ]:
            for _ in range(n):
                track_id += 1
                rows.append(
                    {
                        "manually_selected": False,
                        "candidates": [],
                        "migration_id": mid,
                        "track_id": track_id,
                        "status": status,
                        "search_attempts": attempts,
                        "error_message": "spotify_quota_exceeded"
                        if status == "ERROR"
                        else None,
                    }
                )
        rows[0]["manually_selected"] = True
        rows[0]["candidates"] = [wire("chosen")]
        session.execute(old_matches.insert(), rows)
        session.execute(
            old_matches.update()
            .where(old_matches.c.track_id == 1)
            .values(target_track_id="chosen")
        )
    backup = tmp_path / "checkpoint.db"
    with engine.connect() as conn:
        destination = sqlite3.connect(backup)
        try:
            conn.connection.driver_connection.backup(destination)
        finally:
            destination.close()
    original = backup.read_bytes()
    assert rehearse(backup) == ("0008", "0018")
    assert backup.read_bytes() == original
    command.upgrade(config, "head")
    with Session(engine) as session:
        choice = session.scalar(select(Match).filter_by(track_id=1))
        assert choice.manually_selected and choice.target_track_id == "chosen"
        assert choice.candidates == [wire("chosen")] and choice.decision_version == 0
        assert session.get_one(Migration, mid).current_track_id == 988
    assert api.post(f"/api/migrations/{mid}/resume").status_code == 409
    path = f"/api/migrations/{mid}/progress"
    data = api.get(path).json()
    assert data["status"] == "WAITING_QUOTA" and data["phase"] == "MATCHING"
    assert datetime.fromisoformat(data["resume_at"]).timestamp() == pytest.approx(
        deadline, abs=1e-6, rel=0
    )
    assert (data["processed"], data["total"]) == (987, 2113)
    assert data["counts"] == {
        "MATCHED": 482,
        "REVIEW_REQUIRED": 417,
        "NOT_FOUND": 88,
        "ERROR": 1,
    }
    stats = data["spotify_usage"]
    assert stats["historical_estimate"] == 2100 and stats["total"] == 0
    assert data == api.get(path).json()
    upstream.assert_not_called()


def quota(delay: str | None = "60") -> httpx.Response:
    return httpx.Response(
        429,
        headers={"Retry-After": delay} if delay is not None else {},
        json={"error": {"reason": "QUOTA_EXCEEDED"}},
    )


@pytest.fixture
def quota_clock(monkeypatch: pytest.MonkeyPatch) -> Mock:
    clock = Mock(return_value=1800000000.0)
    monkeypatch.setattr("app.services.migration_worker.time", clock)
    return clock


def enable_quota(api: TestClient, url: str, enabled: bool = True):
    reply = api.post(url + "/quota-auto-resume", json={"enabled": enabled})
    assert reply.status_code == 200
    assert reply.json()["quota_auto_resume"] is enabled
    return reply.json()["auto_resume_pending"]


@pytest.mark.parametrize("restart_before", [True, False])
def test_quota_timer_survives_restart(
    api, upstream, wait_for_migration, quota_clock, restart_before
):
    mid, _ = snapshot(api, source_track(), source_track("22"))
    url = f"/api/migrations/{mid}"
    upstream.side_effect = [page(wire()), quota(), page(wire())]
    assert api.post(url + "/start").status_code == 202
    wait_for_migration(api, mid, "WAITING_QUOTA")
    old = api.get(url + "/progress").json()
    assert not old["quota_auto_resume"] and not old["auto_resume_pending"]
    assert old["processed"] == 1
    assert datetime.fromisoformat(old["resume_at"]).timestamp() == quota_clock() + 60
    assert enable_quota(api, url)
    assert api.post(url + "/resume").status_code == 409
    api.app.state.migration_worker.close()
    quota_clock.return_value += 59 if restart_before else 61
    with TestClient(create_app()) as restarted:
        if restart_before:
            state = restarted.get(url + "/progress").json()
            assert (
                state["auto_resume_pending"] and state["resume_at"] == old["resume_at"]
            )
            assert upstream.call_count == 2
            quota_clock.return_value += 1
            restarted.app.state.migration_worker.wake()
        assert wait_for_migration(restarted, mid, "AWAITING_REVIEW")["counts"] == {
            "MATCHED": 2
        }
    assert upstream.call_count == 3


@pytest.mark.parametrize("delay", [None, "invalid", "-1", "1_0", "+0", "9" * 100])
def test_quota_bad_deadline_requires_manual_resume(
    api, upstream, wait_for_migration, quota_clock, delay
):
    mid, _ = snapshot(api, source_track())
    url = f"/api/migrations/{mid}"
    enable_quota(api, url)
    upstream.side_effect = [quota(delay), page(wire())]
    api.post(url + "/start")
    wait_for_migration(api, mid, "WAITING_QUOTA")
    state = api.get(url + "/progress").json()
    assert state["resume_at"] is None and not state["auto_resume_pending"]
    assert upstream.call_count == 1
    assert api.post(url + "/resume").status_code == 202
    wait_for_migration(api, mid, "AWAITING_REVIEW")
    assert upstream.call_count == 2


def test_repeated_quota_exhausts_retry_until_real_progress(
    api, upstream, wait_for_migration, quota_clock
):
    mid, _ = snapshot(api, source_track(), source_track("22"))
    url = f"/api/migrations/{mid}"
    enable_quota(api, url)
    upstream.side_effect = [
        quota("0"),
        quota("10"),
        page(wire()),
        quota("0"),
        page(wire()),
    ]
    api.post(url + "/start")
    deadline = monotonic() + 3
    while upstream.call_count < 2:
        assert monotonic() < deadline
        sleep(0.01)
    wait_for_migration(api, mid, "WAITING_QUOTA")
    assert not enable_quota(api, url, False)
    assert not enable_quota(api, url)
    assert api.post(url + "/resume").status_code == 409
    quota_clock.return_value += 10
    assert api.post(url + "/resume").status_code == 202
    wait_for_migration(api, mid, "AWAITING_REVIEW")
    assert upstream.call_count == 5


@pytest.mark.parametrize("action", ["pause", "cancel", "disable"])
def test_quota_timer_respects_user_action(
    api, upstream, wait_for_migration, quota_clock, action
):
    mid, _ = snapshot(api, source_track())
    url = f"/api/migrations/{mid}"
    enable_quota(api, url)
    upstream.side_effect = [quota(), page(wire())]
    api.post(url + "/start")
    wait_for_migration(api, mid, "WAITING_QUOTA")
    if action == "disable":
        assert not enable_quota(api, url, False)
    else:
        assert api.post(url + "/" + action).status_code == 200
    api.app.state.migration_worker.close()
    quota_clock.return_value += 61
    with TestClient(create_app()) as restarted:
        progress = restarted.get(url + "/progress").json()
        assert (
            progress["status"]
            == {"pause": "PAUSED", "cancel": "CANCELLED", "disable": "WAITING_QUOTA"}[
                action
            ]
        )
        assert not progress["auto_resume_pending"]
        assert upstream.call_count == 1
        if action == "cancel":
            assert restarted.post(url + "/resume").status_code == 409
            assert (
                restarted.post(
                    url + "/quota-auto-resume", json={"enabled": True}
                ).status_code
                == 409
            )
        else:
            assert restarted.post(url + "/resume").status_code == 202
            wait_for_migration(restarted, mid, "AWAITING_REVIEW")
    assert upstream.call_count == (1 if action == "cancel" else 2)


def test_quota_timer_and_resume_share_one_worker(
    api, upstream, wait_for_migration, quota_clock
):
    mid, _ = snapshot(api, source_track())
    url = f"/api/migrations/{mid}"
    enable_quota(api, url)
    upstream.side_effect = [quota(), page(wire())]
    api.post(url + "/start")
    wait_for_migration(api, mid, "WAITING_QUOTA")
    quota_clock.return_value += 60
    barrier = Barrier(2)

    def resume():
        barrier.wait(timeout=3)
        return api.post(url + "/resume").status_code

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(resume)
        barrier.wait(timeout=3)
        api.app.state.migration_worker.wake()
        assert future.result() in (202, 409)
    wait_for_migration(api, mid, "AWAITING_REVIEW")
    assert upstream.call_count == 2


def test_each_completed_track_unlocks_one_new_quota_retry(
    api, upstream, wait_for_migration, quota_clock
):
    mid, _ = snapshot(api, source_track(), source_track("22"))
    url = f"/api/migrations/{mid}"
    enable_quota(api, url)
    upstream.side_effect = [quota("0"), page(wire()), quota("0"), page(wire())]
    assert api.post(url + "/start").status_code == 202
    wait_for_migration(api, mid, "AWAITING_REVIEW")
    assert upstream.call_count == 4
    assert all(call.args[0].method == "GET" for call in upstream.call_args_list)


@pytest.mark.parametrize(
    ("inline", "full", "candidate", "expected", "reason"),
    [
        ({"contentWarning": "explicit"}, {}, {"explicit": True}, "MATCHED", None),
        ({}, {"contentWarning": "explicit"}, {"explicit": True}, "MATCHED", None),
        ({}, {}, {"explicit": True}, "REVIEW_REQUIRED", "explicit_unknown"),
        (
            {"explicit": False},
            {"contentWarning": "explicit"},
            {"explicit": True},
            "REVIEW_REQUIRED",
            "explicit_conflict",
        ),
        (
            {},
            {"explicit": False, "contentWarning": "explicit"},
            {"explicit": False},
            "REVIEW_REQUIRED",
            "explicit_conflict",
        ),
        (
            {"explicit": True},
            {"explicit": False},
            {"explicit": True},
            "REVIEW_REQUIRED",
            "explicit_conflict",
        ),
        (
            {},
            {"contentWarning": "explicit"},
            {"explicit": False},
            "REVIEW_REQUIRED",
            "version_conflict",
        ),
        (
            {},
            {"contentWarning": "explicit"},
            {"explicit": True, "name": "Numb (Clean)"},
            "REVIEW_REQUIRED",
            "version_conflict",
        ),
        (
            {"isrc": ISRC},
            {"isrc": "GBBBB0600002"},
            {},
            "REVIEW_REQUIRED",
            "source_isrc_conflict",
        ),
        ({"isrc": ISRC}, {}, {"is_playable": False}, "UNAVAILABLE", "unavailable"),
        (
            {"isrc": ISRC},
            {},
            {"is_playable": None},
            "REVIEW_REQUIRED",
            "availability_unknown",
        ),
        (
            {"isrc": ISRC},
            {},
            {"duration_ms": 100000},
            "REVIEW_REQUIRED",
            "duration_conflict",
        ),
        (
            {"isrc": ISRC},
            {},
            {"name": "Numb (Live)"},
            "REVIEW_REQUIRED",
            "version_conflict",
        ),
        (
            {"isrc": ISRC},
            {},
            {"name": "Numb (Remix)"},
            "REVIEW_REQUIRED",
            "version_conflict",
        ),
    ],
)
def test_recording_evidence_does_not_override_strict_checks(
    api, upstream, wait_for_migration, inline, full, candidate, expected, reason
):
    track = source_track()
    embedded = yandex.Track.de_json({"id": 11, **inline}, None)
    entry = yandex.SourceEntry("11", None, None, None, embedded)
    _apply_metadata(track, entry, yandex.Track.de_json({"id": 11, **full}, None))
    mid, lists = snapshot(api, track)
    upstream.side_effect = lambda request: page(wire(**candidate))
    api.post(f"/api/migrations/{mid}/start")
    wait_for_migration(api, mid, "AWAITING_REVIEW")
    item = results(api, mid, lists[0])[0]["match"]
    assert item["status"] == expected
    if reason:
        assert reason in item["reasons"]
    else:
        upstream.assert_called_once()
    assert item["candidates"][0]["explicit"] == candidate.get("explicit", False)
    first = upstream.call_args_list[0].args[0].url.params["q"]
    if inline.get("isrc") == ISRC and "isrc" not in full:
        assert first == f"isrc:{ISRC}"
    else:
        assert first.startswith("track:")


def test_offline_audit_replays_complete_results_and_protects_decisions(
    api, upstream, wait_for_migration
):
    mid, _ = snapshot(
        api, *(source_track(str(i), source_metadata={}, isrc=None) for i in range(5))
    )
    upstream.side_effect = [page(wire(explicit=True)) for _ in range(5)]
    url = f"/api/migrations/{mid}"
    assert api.post(url + "/start").status_code == 202
    assert wait_for_migration(api, mid, "AWAITING_REVIEW")["counts"] == {
        "REVIEW_REQUIRED": 5
    }
    engine = api.app.state.database_engine
    path = Path(engine.url.database)
    assert compare(path, mid)["changes"] == []
    with Session(engine) as session, session.begin():
        rows = session.scalars(select(Match).order_by(Match.id)).all()
        for row in rows:
            session.get_one(Track, row.track_id).source_metadata = {
                "content_warning": "explicit",
            }
        rows[1].manually_selected = True
        rows[2].candidates = [{**rows[2].candidates[0], "candidate_count": 6}]
        rows[3].candidates = [
            {k: v for k, v in rows[3].candidates[0].items() if k != "explicit"}
        ]
        rows[4].status = "SKIPPED"
    before = api.get(url + "/tracks?status=all").json()
    report = compare(path, mid)
    assert report["incomplete_review_ids"] == [3, 4]
    assert report["counts"]["protected"] == 2
    assert report["counts"]["rescored"] == 1
    (change,) = report["changes"]
    assert change["match_id"] == 1
    assert change["before"]["status"] == "REVIEW_REQUIRED"
    assert change["after"]["status"] == "MATCHED"
    assert change["after"]["score"] == 100
    assert before == api.get(url + "/tracks?status=all").json()
    with Session(engine) as session, session.begin():
        session.get_one(Migration, mid).confirmed_import = {"test": True}
    locked = compare(path, mid)
    assert locked["counts"]["protected"] == 5 and not locked["changes"]
    assert upstream.call_count == 5


def two_pass_snapshot(api: TestClient, *tracks: Track, defer=False):
    mid, playlists = snapshot(api, *tracks)
    with api.app.state.migration_worker.write() as session:
        session.get_one(Migration, mid).options = {
            "two_pass": True,
            "defer_extended": defer,
        }
    return mid, playlists


def test_defer_and_resume_extended_after_restart(api, upstream, wait_for_migration):
    mid, playlists = two_pass_snapshot(
        api, source_track(), source_track("22", isrc=None), defer=True
    )
    url = f"/api/migrations/{mid}"
    upstream.side_effect = [page(), page(wire()), page(wire())]
    assert api.post(url + "/start").status_code == 202
    wait_for_migration(api, mid, "PAUSED")
    assert upstream.call_count == 2
    assert [row["match"]["status"] for row in results(api, mid, playlists[0])] == [
        "PENDING",
        "MATCHED",
    ]
    progress = api.get(url + "/progress").json()
    assert progress["search"]["extended_remaining"] == 1
    assert progress["processed"] == 0 and progress["total"] == 1
    api.app.state.migration_worker.close()
    with TestClient(create_app()) as restarted:
        assert restarted.post(url + "/resume").status_code == 202
        assert wait_for_migration(restarted, mid, "AWAITING_REVIEW")["counts"] == {
            "MATCHED": 2
        }
        assert restarted.get(url + "/progress").json()["spotify_usage"][
            "search_passes"
        ] == {"1": 2, "2": 1}
    assert upstream.call_count == 3


def test_two_pass_resume_same_page_after_quota(api, upstream, wait_for_migration):
    mid, playlists = two_pass_snapshot(api, source_track())
    url = f"/api/migrations/{mid}"
    upstream.side_effect = [
        page(wire("other", name="Other", external_ids={})),
        httpx.Response(429, json={"error": {"reason": "QUOTA_EXCEEDED"}}),
        page(wire()),
    ]
    api.post(url + "/start")
    wait_for_migration(api, mid, "WAITING_QUOTA")
    api.app.state.migration_worker.close()
    with TestClient(create_app()) as restarted:
        assert restarted.post(url + "/resume").status_code == 202
        wait_for_migration(restarted, mid, "AWAITING_REVIEW")
        match = results(restarted, mid, playlists[0])[0]["match"]
        assert match["search_attempts"] == 3
        assert {candidate["id"] for candidate in match["candidates"]} == {
            "target",
            "other",
        }
    first, second, third = [item.args[0].url for item in upstream.call_args_list]
    assert first != second == third


@pytest.mark.parametrize("budget", [1], indirect=True)
def test_one_attempt_distinguishes_error_from_empty_page(
    api, upstream, wait_for_migration
):
    mid, playlists = two_pass_snapshot(api, source_track(), source_track("22"))
    url = f"/api/migrations/{mid}"
    upstream.side_effect = [
        page(),
        httpx.Response(429, json={"error": {"reason": "QUOTA_EXCEEDED"}}),
    ]
    api.post(url + "/start")
    wait_for_migration(api, mid, "WAITING_QUOTA")
    api.post(url + "/resume")
    assert wait_for_migration(api, mid, "AWAITING_REVIEW")["counts"] == {
        "NOT_FOUND": 1,
        "ERROR": 1,
    }
    assert (
        results(api, mid, playlists[0])[1]["match"]["error"]
        == "spotify_search_budget_exhausted"
    )
    api.post(url + "/retry")
    assert api.get(url).json()["status"] == "AWAITING_REVIEW"
    assert upstream.call_count == 2


def test_legacy_switch_keeps_completed_and_quarantines_interrupted(
    api, upstream, wait_for_migration
):
    mid, playlists = snapshot(
        api, source_track(), source_track("22"), source_track("33")
    )
    url = f"/api/migrations/{mid}"
    upstream.side_effect = [
        page(wire()),
        httpx.Response(429, json={"error": {"reason": "QUOTA_EXCEEDED"}}),
        page(wire()),
    ]
    api.post(url + "/start")
    wait_for_migration(api, mid, "WAITING_QUOTA")
    api.app.state.migration_worker.wait_for_migrations({mid})
    assert api.get(url + "/progress").json()["search"] is None
    assert api.post(url + "/two-pass", json={"defer_extended": True}).status_code == 200
    api.post(url + "/resume")
    wait_for_migration(api, mid, "AWAITING_REVIEW")
    matches = [row["match"] for row in results(api, mid, playlists[0])]
    assert [match["status"] for match in matches] == [
        "MATCHED",
        "REVIEW_REQUIRED",
        "MATCHED",
    ]
    assert matches[1]["reasons"] == ["legacy_cursor_missing"]
    assert upstream.call_count == 3


@pytest.mark.skipif(
    os.getenv("MB_SCALE_TEST") != "1", reason="Opt-in SQLite throughput test"
)
def test_first_pass_2113(api, upstream):
    mid, _ = two_pass_snapshot(
        api,
        *(source_track(str(i), isrc=None, title=f"Song {i}") for i in range(2113)),
        defer=True,
    )
    upstream.side_effect = lambda request: page()
    url = f"/api/migrations/{mid}"
    api.post(url + "/start")
    deadline = monotonic() + 150
    while monotonic() < deadline and api.get(url).json()["status"] == "MATCHING":
        sleep(0.25)
    state = api.get(url).json()
    assert state["status"] == "PAUSED"
    assert state["counts"] == {"PENDING": 2113}
    assert (
        upstream.call_count
        == len({item.args[0].url for item in upstream.call_args_list})
        == 2113
    )


def test_restart_after_last_primary_commit_before_pass_transition(
    api, upstream, wait_for_migration
):
    mid, playlists = two_pass_snapshot(api, source_track(), defer=True)
    url = f"/api/migrations/{mid}"
    upstream.side_effect = [page(), page(wire())]
    api.post(url + "/start")
    wait_for_migration(api, mid, "PAUSED")
    worker = api.app.state.migration_worker
    worker.close()
    # Recreate the durable state immediately before _start_extended.
    with worker.write() as session:
        job = session.get_one(Migration, mid)
        job.options = {"two_pass": True}
        job.status = "MATCHING"
    with TestClient(create_app()) as restarted:
        assert restarted.get(url).json()["status"] == "PAUSED"
        restarted.post(url + "/resume")
        wait_for_migration(restarted, mid, "AWAITING_REVIEW")
        assert results(restarted, mid, playlists[0])[0]["match"]["search_attempts"] == 2
    assert (
        upstream.call_args_list[0].args[0].url != upstream.call_args_list[1].args[0].url
    )


def test_resume_nonzero_offset_and_merge_uri(api, upstream, wait_for_migration):
    mid, playlists = two_pass_snapshot(
        api, source_track(title="numb", artists=["linkin park"], album=None, isrc=None)
    )
    url = f"/api/migrations/{mid}"
    item = wire("other", name="Other", external_ids={})
    upstream.side_effect = [
        page(item, next_page="next"),
        page(),
        page(),
        httpx.Response(429, json={"error": {"reason": "QUOTA_EXCEEDED"}}),
        page(item, wire()),
    ]
    api.post(url + "/start")
    wait_for_migration(api, mid, "WAITING_QUOTA")
    api.post(url + "/resume")
    wait_for_migration(api, mid, "AWAITING_REVIEW")
    requests = [entry.args[0].url for entry in upstream.call_args_list]
    assert requests[-1] == requests[-2] and requests[-1].params["offset"] == "10"
    match = results(api, mid, playlists[0])[0]["match"]
    assert match["search_attempts"] == 5 and len(match["candidates"]) == 2


@pytest.mark.parametrize("budget", [3], indirect=True)
def test_second_pass_retries_cannot_reset_budget(
    api, upstream, monkeypatch, wait_for_migration
):
    monkeypatch.setattr(spotify, "sleep", Mock())
    mid, playlists = two_pass_snapshot(api, source_track())
    upstream.side_effect = [page(), httpx.Response(503), httpx.Response(503)]
    url = f"/api/migrations/{mid}"
    api.post(url + "/start")
    wait_for_migration(api, mid, "FAILED")
    assert (
        results(api, mid, playlists[0])[0]["match"]["error"]
        == "spotify_search_budget_exhausted"
    )
    api.post(url + "/retry")
    wait_for_migration(api, mid, "AWAITING_REVIEW")
    assert upstream.call_count == 3


def test_crash_after_reserving_last_attempt_does_not_send_again(
    api, upstream, wait_for_migration
):
    mid, playlists = two_pass_snapshot(api, source_track(), defer=True)
    url = f"/api/migrations/{mid}"
    upstream.side_effect = [page()]
    api.post(url + "/start")
    wait_for_migration(api, mid, "PAUSED")
    worker = api.app.state.migration_worker
    worker.close()
    with worker.write() as session:
        session.get_one(Migration, mid).status = "MATCHING"
        session.scalars(select(SearchQueue)).one().attempts = 5
    with TestClient(create_app()) as restarted:
        restarted.post(url + "/resume")
        wait_for_migration(restarted, mid, "AWAITING_REVIEW")
        match = results(restarted, mid, playlists[0])[0]["match"]
        assert match["error"] == "spotify_search_budget_exhausted"
        assert match["search_attempts"] == 5
    upstream.assert_called_once()


def test_two_pass_skips_unavailable_and_manual_decisions(
    api, upstream, wait_for_migration
):
    mid, _ = two_pass_snapshot(api, source_track(), source_track("22"))
    with api.app.state.migration_worker.write() as session:
        first, second = session.scalars(select(Track).order_by(Track.id))
        for item in session.scalars(
            select(PlaylistItem).where(PlaylistItem.track_id == first.id)
        ):
            item.available = False
        session.add(
            Match(
                migration_id=mid,
                track_id=second.id,
                status="SKIPPED",
                manually_selected=True,
            )
        )
    api.post(f"/api/migrations/{mid}/start")
    assert wait_for_migration(api, mid, "AWAITING_REVIEW")["counts"] == {
        "SKIPPED": 1,
        "UNAVAILABLE": 1,
    }
    upstream.assert_not_called()


def repeat_collection(api, *, market="", target=2, extra=0):
    with api.app.state.migration_worker.write() as session:
        job = Migration(
            source_connection_id=1,
            target_connection_id=target,
            status="CREATED",
            options={"two_pass": True, "market": market},
        )
        session.add(job)
        session.add_all(
            source_track(f"new{i}", isrc=f"USAAA27{i:05}") for i in range(extra)
        )
        session.flush()
        playlist = Playlist(
            migration_id=job.id, source_playlist_id="5", name="Again", status="FETCHED"
        )
        session.add(playlist)
        session.flush()
        for position, tid in enumerate(
            session.scalars(select(Track.id).order_by(Track.id))
        ):
            session.add(
                PlaylistItem(playlist_id=playlist.id, track_id=tid, position=position)
            )
        return job.id, playlist.id


def start_and_review(api, mid, wait_for_migration):
    assert api.post(f"/api/migrations/{mid}/start").status_code == 202
    return wait_for_migration(api, mid, "AWAITING_REVIEW")


CACHED_ID = "A" * 22
OTHER_ID = "B" * 22


def test_cache_repeat_plus_100_and_one_stale(api, upstream, wait_for_migration):
    mid, _ = two_pass_snapshot(api, source_track(), source_track("22"))
    upstream.side_effect = lambda request: page(
        wire(
            CACHED_ID,
            external_ids={"isrc": request.url.params["q"].removeprefix("isrc:")},
        )
    )
    start_and_review(api, mid, wait_for_migration)
    assert upstream.call_count == 2
    upstream.reset_mock()
    mid, pid = repeat_collection(api)
    assert start_and_review(api, mid, wait_for_migration)["counts"] == {"MATCHED": 2}
    stats = api.get(f"/api/migrations/{mid}/progress").json()["spotify_usage"]
    assert (
        stats["mapping_hits"] == 2 and stats["total"] == stats["searched_tracks"] == 0
    )
    assert all(item["match"]["search_attempts"] == 0 for item in results(api, mid, pid))
    upstream.assert_not_called()
    with api.app.state.migration_worker.write() as session:
        session.scalars(select(MatchCache)).first().algorithm = "outdated"
    mid, _ = repeat_collection(api, extra=100)
    assert start_and_review(api, mid, wait_for_migration)["counts"] == {"MATCHED": 102}
    assert upstream.call_count == 101


@pytest.mark.parametrize(
    "change", ["market", "version", "availability", "account", "expiry"]
)
def test_cache_invalidated(api, upstream, wait_for_migration, change):
    mid, _ = two_pass_snapshot(api, source_track())
    upstream.side_effect = lambda request: page(wire(CACHED_ID))
    start_and_review(api, mid, wait_for_migration)
    options = {}
    with api.app.state.migration_worker.write() as session:
        entry = session.scalars(select(MatchCache)).one()
        if change == "market":
            options["market"] = "DE"
        elif change == "version":
            session.scalars(select(Track)).one().source_metadata = {"version": "Live"}
        elif change == "availability":
            entry.candidates = [{**entry.candidates[0], "is_playable": False}]
        elif change == "expiry":
            entry.checked_at = datetime(2000, 1, 1)
        elif change == "account":
            account = create_connection(
                session,
                provider="spotify",
                external_user_id="another",
                credentials=spotify.Tokens(
                    access_token="test",
                    refresh_token="refresh",
                    expires_at=time() + 3600,
                )
                .model_dump_json()
                .encode(),
            )
            session.flush()
            options["target"] = account.id
    upstream.reset_mock()
    mid, _ = repeat_collection(api, **options)
    start_and_review(api, mid, wait_for_migration)
    assert upstream.called


@pytest.mark.parametrize("connection", [1, 2])
def test_cache_manual_skip_reset_and_account_erasure(
    api, upstream, wait_for_migration, connection
):
    mid, playlists = two_pass_snapshot(api, source_track())
    upstream.side_effect = [
        page(wire(CACHED_ID), wire(OTHER_ID, name="Different", external_ids={})),
        page(wire(CACHED_ID)),
    ]
    start_and_review(api, mid, wait_for_migration)
    match = results(api, mid, playlists[0])[0]["match"]
    path = f"/api/matches/{match['id']}"
    assert (
        api.patch(path, json={"action": "select", "candidate_id": OTHER_ID}).status_code
        == 200
    )
    assert api.patch(path, json={"action": "skip"}).status_code == 200
    mid, pid = repeat_collection(api)
    start_and_review(api, mid, wait_for_migration)
    chosen = results(api, mid, pid)[0]["match"]
    assert chosen["manually_selected"] and chosen["target_track_id"] == OTHER_ID
    assert upstream.call_count == 1
    assert api.delete(f"/api/matches/{chosen['id']}/cache").status_code == 200
    assert results(api, mid, pid)[0]["match"] == chosen
    mid, _ = repeat_collection(api)
    start_and_review(api, mid, wait_for_migration)
    assert upstream.call_count == 2
    assert api.delete(f"/api/connections/{connection}").status_code == 204
    with Session(api.app.state.database_engine) as session:
        assert not session.scalar(select(MatchCache))


def test_cache_history_preview_conflicts_idempotency(api, upstream, wait_for_migration):
    mid, playlists = snapshot(api, source_track(), source_track("22"))
    upstream.side_effect = [page(wire(CACHED_ID)), page(wire(CACHED_ID))]
    start_and_review(api, mid, wait_for_migration)
    before = results(api, mid, playlists[0])
    choice = {"source_connection_id": 1, "target_connection_id": 2}
    preview = api.post("/api/match-cache/preview", json=choice).json()
    assert preview["eligible"] == 2
    with api.app.state.migration_worker.write() as session:
        assert session.scalar(select(MatchCache)) is None
        original = session.scalars(select(Match).order_by(Match.id)).first()
        job = Migration(
            source_connection_id=1, target_connection_id=2, status="COMPLETED"
        )
        session.add(job)
        session.flush()
        session.add(
            Match(
                migration_id=job.id,
                track_id=original.track_id,
                status="MATCHED",
                confidence=100,
                target_track_id=OTHER_ID,
                candidates=[
                    {
                        **original.candidates[0],
                        "id": OTHER_ID,
                        "uri": f"spotify:track:{OTHER_ID}",
                    }
                ],
            )
        )
    path = "/api/match-cache/apply"
    assert api.post(path, json={**choice, "token": preview["token"]}).status_code == 409
    preview = api.post("/api/match-cache/preview", json=choice).json()
    assert preview["eligible"] == preview["conflicts"] == 1
    confirmation = {**choice, "token": preview["token"]}
    assert api.post(path, json=confirmation).json() == preview
    assert api.post(path, json=confirmation).json()["eligible"] == 0
    assert results(api, mid, playlists[0]) == before
    mid, pid = repeat_collection(api)
    assert start_and_review(api, mid, wait_for_migration)["counts"] == {
        "MATCHED": 1,
        "REVIEW_REQUIRED": 1,
    }
    first = results(api, mid, pid)[0]["match"]
    assert first["reasons"] == ["cache_conflict"] and len(first["candidates"]) == 2
    assert upstream.call_count == 2


@pytest.mark.skipif(
    os.getenv("MB_SCALE_TEST") != "1", reason="Opt-in SQLite throughput test"
)
def test_cache_2113_then_100_new_tracks(api, upstream):
    def run(mid, total, expected):
        url = f"/api/migrations/{mid}"
        upstream.reset_mock()
        assert api.post(url + "/start").status_code == 202
        deadline = monotonic() + 120
        while monotonic() < deadline and api.get(url).json()["status"] == "MATCHING":
            sleep(0.25)
        state = api.get(url).json()
        assert state["status"] == "AWAITING_REVIEW"
        assert state["counts"] == {"MATCHED": total}
        assert upstream.call_count == expected
        stats = api.get(url + "/progress").json()["spotify_usage"]
        assert stats["mapping_hits"] == total - expected
        assert stats["total"] == expected

    def lookup(request):
        isrc = request.url.params["q"].removeprefix("isrc:")
        return page(wire(isrc.rjust(22, "0"), external_ids={"isrc": isrc}))

    upstream.side_effect = lookup
    mid, _ = two_pass_snapshot(
        api, *(source_track(str(i), isrc=f"USAAA26{i:05}") for i in range(2113))
    )
    run(mid, 2113, 2113)
    mid, _ = repeat_collection(api)
    run(mid, 2113, 0)
    mid, _ = repeat_collection(api, extra=100)
    run(mid, 2213, 100)


def test_cache_repeat_search_observes_new_restrictions(
    api, upstream, wait_for_migration
):
    mid, playlists = two_pass_snapshot(api, source_track())
    upstream.side_effect = [
        page(wire(CACHED_ID)),
        page(wire(CACHED_ID, is_playable=False)),
        page(wire(OTHER_ID)),
    ]
    start_and_review(api, mid, wait_for_migration)
    match = results(api, mid, playlists[0])[0]["match"]
    result = api.post(f"/api/matches/{match['id']}/search", json={"query": "Numb"})
    assert result.json()["status"] == "UNAVAILABLE"
    mid, pid = repeat_collection(api)
    start_and_review(api, mid, wait_for_migration)
    assert results(api, mid, pid)[0]["match"]["target_track_id"] == OTHER_ID
    assert upstream.call_count == 3


def test_cache_stale_manual_requires_confirmation(api, upstream, wait_for_migration):
    mid, playlists = two_pass_snapshot(api, source_track())
    upstream.side_effect = [page(wire(CACHED_ID))]
    start_and_review(api, mid, wait_for_migration)
    match = results(api, mid, playlists[0])[0]["match"]
    assert (
        api.patch(
            f"/api/matches/{match['id']}",
            json={"action": "select", "candidate_id": CACHED_ID},
        ).status_code
        == 200
    )
    with api.app.state.migration_worker.write() as session:
        session.scalars(select(Track)).one().source_metadata = {"version": "Live"}
    mid, pid = repeat_collection(api)
    start_and_review(api, mid, wait_for_migration)
    stale = results(api, mid, pid)[0]["match"]
    assert stale["status"] == "REVIEW_REQUIRED" and stale["reasons"] == ["cache_stale"]
    assert (
        stale["target_track_id"] is None and stale["candidates"][0]["id"] == CACHED_ID
    )
    upstream.assert_called_once()


def test_cache_history_skips_truncated_evidence_and_unavailable_tracks(
    api, upstream, wait_for_migration
):
    mid, _ = snapshot(api, source_track(), source_track("22"), source_track("33"))
    upstream.side_effect = lambda request: page(wire(CACHED_ID))
    start_and_review(api, mid, wait_for_migration)
    with api.app.state.migration_worker.write() as session:
        first, second, third = session.scalars(select(Match).order_by(Match.id))
        first.candidates = [{**first.candidates[0], "candidate_count": 10}]
        second.candidates = [{**second.candidates[0], "is_playable": False}]
        third.candidates = [{**third.candidates[0], "uri": f"spotify:track:{OTHER_ID}"}]
    preview = api.post(
        "/api/match-cache/preview",
        json={"source_connection_id": 1, "target_connection_id": 2},
    ).json()
    assert preview["eligible"] == preview["conflicts"] == 0


def test_cache_version_removed_in_new_snapshot():
    track = source_track(source_metadata={"version": "Live"})
    entry = yandex.SourceEntry(
        "11", None, None, None, yandex.Track.de_json({"id": 11, "title": "Numb"}, None)
    )
    _apply_metadata(track, entry, None)
    assert "version" not in track.source_metadata


def test_offline_review_resolves_pending_and_defers_next(
    api, upstream, wait_for_migration
):
    mid, playlists = two_pass_snapshot(
        api, source_track(), source_track("22"), defer=True
    )
    url = f"/api/migrations/{mid}"
    upstream.side_effect = [
        page(wire(CACHED_ID, external_ids={}, name="Other")),
        page(),
        page(wire(OTHER_ID)),
    ]
    api.post(url + "/start")
    wait_for_migration(api, mid, "PAUSED")
    rows = api.get(url + "/tracks?status=attention").json()["items"]
    first, second = [r["match"] for r in rows]
    assert first["status"] == second["status"] == "PENDING"
    assert (
        api.patch(
            f"/api/matches/{first['id']}",
            json={
                "action": "select",
                "candidate_id": CACHED_ID,
                "version": first["version"],
            },
        ).status_code
        == 200
    )
    assert api.get(url + "/tracks?status=attention").json()["total"] == 1
    assert upstream.call_count == 2
    api.post(url + "/resume")
    wait_for_migration(api, mid, "AWAITING_REVIEW")
    assert [r["match"]["target_track_id"] for r in results(api, mid, playlists[0])] == [
        CACHED_ID,
        OTHER_ID,
    ]
    assert upstream.call_count == 3


def test_pause_during_extended_page_preserves_manual_choice(
    api, upstream, wait_for_migration
):
    mid, playlists = two_pass_snapshot(api, source_track())
    started, release = Event(), Event()
    url = f"/api/migrations/{mid}"

    def respond(request):
        if request.url.params["q"].startswith("isrc:"):
            return page(wire(CACHED_ID, external_ids={}, name="Other"))
        started.set()
        assert release.wait(5)
        return page(wire(OTHER_ID))

    upstream.side_effect = respond
    api.post(url + "/start")
    try:
        assert started.wait(3)
        assert api.post(url + "/pause").status_code == 200
        row = results(api, mid, playlists[0])[0]["match"]
        assert row["status"] == "PENDING"
        saved = api.patch(
            f"/api/matches/{row['id']}",
            json={
                "version": row["version"],
                "action": "select",
                "candidate_id": CACHED_ID,
            },
        )
        assert saved.status_code == 200
    finally:
        release.set()
    api.app.state.migration_worker.wait_for_migrations({mid})
    api.post(url + "/resume")
    wait_for_migration(api, mid, "AWAITING_REVIEW")
    result = results(api, mid, playlists[0])[0]["match"]
    assert result["manually_selected"] and result["target_track_id"] == CACHED_ID
    assert result["version"] == saved.json()["version"]
    assert upstream.call_count == 2


def test_one_request_cold_search_commits_before_http_and_keeps_usage(
    api, upstream, wait_for_migration
):
    mid, _ = two_pass_snapshot(
        api, *(source_track(str(n), isrc=f"USAAA26{n:05}") for n in range(4))
    )
    engine = api.app.state.database_engine
    commits = []
    checkpoints = []

    def committed(_conn):
        commits.append(None)

    def lookup(request):
        isrc = request.url.params["q"].removeprefix("isrc:")
        # A separate connection must see the current track and reservation together.
        with Session(engine) as session:
            current = session.get_one(Migration, mid).current_track_id
            row = session.get_one(SearchQueue, (mid, current))
            checkpoints.append(
                (len(commits), session.get_one(Track, current).isrc, row.attempts)
            )
        return page(wire(isrc.rjust(22, "0"), external_ids={"isrc": isrc}))

    upstream.side_effect = lookup
    event.listen(engine, "commit", committed)
    try:
        assert start_and_review(api, mid, wait_for_migration)["counts"] == {
            "MATCHED": 4
        }
    finally:
        event.remove(engine, "commit", committed)
    assert [(isrc, attempts) for _, isrc, attempts in checkpoints] == [
        (f"USAAA26{n:05}", 1) for n in range(4)
    ]
    assert all(0 < b[0] - a[0] <= 3 for a, b in pairwise(checkpoints))
    stats = api.get(f"/api/migrations/{mid}/progress").json()["spotify_usage"]
    assert stats["total"] == stats["searched_tracks"] == 4


def test_pausing_before_inline_retry_preserves_reservation(
    api, upstream, wait_for_migration, monkeypatch
):
    mid, lists = two_pass_snapshot(api, source_track())
    url = f"/api/migrations/{mid}"
    started, release = Event(), Event()

    def backoff(_delay):
        started.set()
        assert release.wait(5)

    monkeypatch.setattr(spotify, "sleep", backoff)
    upstream.side_effect = [httpx.Response(503), page(wire(CACHED_ID))]
    assert api.post(url + "/start").status_code == 202
    try:
        assert started.wait(3)
        assert api.post(url + "/pause").status_code == 200
    finally:
        release.set()
    api.app.state.migration_worker.wait_for_migrations({mid})
    assert upstream.call_count == 1
    with Session(api.app.state.database_engine) as session:
        assert session.scalars(select(SearchQueue)).one().attempts == 1
    assert api.get(url + "/progress").json()["spotify_usage"]["total"] == 1
    assert api.post(url + "/resume").status_code == 202
    wait_for_migration(api, mid, "AWAITING_REVIEW")
    assert results(api, mid, lists[0])[0]["match"]["search_attempts"] == 2
    assert upstream.call_count == 2


def test_batch_availability_is_scoped_to_migration_and_includes_repeats(
    api, upstream, wait_for_migration
):
    mid, lists = two_pass_snapshot(api, source_track(), source_track("22"))
    with api.app.state.migration_worker.write() as session:
        # Only the second occurrence in the other collection is playable.
        for item in session.scalars(select(PlaylistItem)):
            item.available = item.playlist_id == lists[1] and item.position == 1
    upstream.side_effect = [page(wire(CACHED_ID))]
    assert start_and_review(api, mid, wait_for_migration)["counts"] == {
        "MATCHED": 1,
        "UNAVAILABLE": 1,
    }
    again, pid = repeat_collection(api)
    with api.app.state.migration_worker.write() as session:
        for item in session.scalars(
            select(PlaylistItem).where(PlaylistItem.playlist_id == pid)
        ):
            item.available = False
    assert start_and_review(api, again, wait_for_migration)["counts"] == {
        "UNAVAILABLE": 2
    }
    assert upstream.call_count == 1


@pytest.mark.parametrize("legacy", [True, False])
def test_explicit_preview_and_undo(
    api, upstream, monkeypatch, wait_for_migration, legacy
):
    mid, _ = two_pass_snapshot(api, source_track(source_metadata={}, isrc=None))
    upstream.side_effect = lambda request: page(wire(CACHED_ID, explicit=True))
    start_and_review(api, mid, wait_for_migration)
    upstream.reset_mock()
    with api.app.state.migration_worker.write() as session:
        m = session.scalar(select(Match))
        assert m.reasons == ["explicit_unknown"]
        if legacy:
            m.candidates = [
                {k: v for k, v in c.items() if k not in ("explicit", "candidate_count")}
                for c in m.candidates
            ]
        key = m.id
    track = Mock(explicit=None, content_warning=None, isrc=None, duration_ms=185000)
    monkeypatch.setattr(yandex, "read_source_tracks", lambda token, ids: {"11": track})
    url = f"/api/migrations/{mid}/explicit"
    assert api.post(url + "/refresh").json()["known"] == 0
    track.content_warning = "explicit"
    view = api.post(url + "/refresh").json()
    assert view == api.get(url).json()
    assert view["rows"][0]["kind"] == ("individual" if legacy else "full")
    choice = {"ids": [key], "token": view["token"]}
    if legacy:
        assert api.post(url + "/apply", json=choice).status_code == 409
        choice = {"individual": key, "token": view["token"]}
    result = api.post(url + "/apply", json=choice).json()
    assert result["undo"] == 1
    assert api.post(url + "/refresh").json() == result
    assert api.post(url + "/apply", json=choice).status_code == 409
    assert api.post(url + "/undo", json={"token": result["token"]}).json()["total"] == 1
    assert api.post(url + "/apply", json=choice).status_code == 409
    with Session(api.app.state.database_engine) as session:
        assert session.scalar(select(Track)).source_metadata == {}
        assert session.get_one(Match, key).reasons == ["explicit_unknown"]
    upstream.assert_not_called()


def test_explicit_batches_conflicts_and_protected_rows(api, monkeypatch):
    mid, _ = snapshot(
        api, *(source_track(str(i), source_metadata={}) for i in range(55))
    )
    worker = api.app.state.migration_worker
    with worker.write() as session:
        session.get_one(Migration, mid).status = "WAITING_QUOTA"
        for i, t in enumerate(session.scalars(select(Track).order_by(Track.id))):
            session.add(
                Match(
                    migration_id=mid,
                    track_id=t.id,
                    status="REVIEW_REQUIRED",
                    manually_selected=i == 0,
                    pending_spotify_id=CACHED_ID if i == 1 else None,
                    reasons=["explicit_unknown"],
                    candidates=[wire(CACHED_ID)],
                )
            )
            if i == 2:
                session.add(
                    SearchQueue(
                        migration_id=mid,
                        track_id=t.id,
                        pass_number=2,
                        attempts=1,
                        cursor={},
                    )
                )
    calls = []

    def read(token, ids):
        calls.append(ids)
        return {
            key: Mock(
                explicit=False,
                content_warning="explicit",
                duration_ms=185000,
                isrc=None,
            )
            for key in ids
        }

    monkeypatch.setattr(yandex, "read_source_tracks", read)
    url = f"/api/migrations/{mid}/explicit"
    view = api.post(url + "/refresh").json()
    assert view["total"] == 52 and view["known"] == 0
    assert list(map(len, calls)) == [50, 2]
    assert set(calls[0] + calls[1]) == set(map(str, range(3, 55)))
    with worker.write() as session:
        session.get_one(Migration, mid).confirmed_import = {"confirmed": True}
    assert api.post(url + "/refresh").status_code == 409
    assert len(calls) == 2
