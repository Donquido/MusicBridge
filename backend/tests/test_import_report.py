import csv
import io
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from time import time
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from alembic import command
from alembic.config import Config
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.database.models import (
    Connection,
    ImportItem,
    Match,
    Migration,
    Playlist,
    PlaylistItem,
    Track,
)
from app.database.queries import create_connection
from app.main import create_app
from app.providers.spotify import Tokens
from app.services.import_plan import ConfirmedImport, build_import_plan, preview_token

ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"
REPORT = "/api/migrations/1/report"
EXPORT = f"{REPORT}/export"
ACCOUNT = "private-account-id"
SECRET = "private-test-token"
TITLE = "=HYPERLINK(private-source-title)"
TARGET = "T" * 22
TARGET_A = "A" * 22
TARGET_B = "B" * 22


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> Mock:
    handler = Mock(side_effect=AssertionError("Unexpected Spotify request"))

    def send(_client, request, **_kwargs):
        return httpx.MockTransport(handler).handle_request(request)

    monkeypatch.setattr(httpx.Client, "send", send)
    return handler


@pytest.fixture
def api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, upstream: Mock
) -> Iterator[TestClient]:
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'reports.db'}")
    monkeypatch.setenv("APP_PORT", "8080")
    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "mock-client")
    monkeypatch.setenv("SPOTIFY_REDIRECT_URI", "")
    monkeypatch.setenv("HTTP_MAX_RETRIES", "0")
    monkeypatch.setenv("ENCRYPTION_KEY", Fernet.generate_key().decode())
    command.upgrade(Config(str(ALEMBIC_INI)), "head")
    with TestClient(create_app()) as client:
        with client.app.state.migration_worker.write() as session:
            tokens = Tokens(
                access_token=SECRET,
                refresh_token="private-refresh",
                expires_at=time() + 3600,
            )
            for i, provider in enumerate(
                ("yandex", "spotify", "yandex", "spotify"), start=1
            ):
                create_connection(
                    session,
                    provider=provider,
                    external_user_id=f"{ACCOUNT}-{i}",
                    credentials=tokens.model_dump_json().encode()
                    if provider == "spotify"
                    else b"yandex-token",
                    display_name="private-display-name",
                )
                session.flush()
            session.add_all(
                [
                    Migration(
                        id=1,
                        source_connection_id=1,
                        target_connection_id=2,
                        status="FAILED",
                        phase="IMPORTING",
                        error_message="spotify_timeout",
                    ),
                    Migration(
                        id=2,
                        source_connection_id=3,
                        target_connection_id=4,
                        status="CREATED",
                        phase="MATCHING",
                    ),
                ]
            )
            session.add_all(
                Track(
                    id=i,
                    provider="yandex",
                    source_id=str(i),
                    title=TITLE if i == 1 else f"Track {i}",
                )
                for i in range(1, 9)
            )
            session.flush()
            session.add_all(
                [
                    Playlist(
                        id=1,
                        migration_id=1,
                        source_playlist_id="liked_tracks",
                        name="private-likes",
                        target_playlist_id=TARGET,
                        status="FETCHED",
                        creation_status="CREATED",
                    ),
                    Playlist(
                        id=2,
                        migration_id=1,
                        source_playlist_id="8",
                        name="private-other",
                        status="FETCHED",
                        creation_status="CREATE_UNCERTAIN",
                        creation_error="spotify_playlist_creation_unknown",
                    ),
                    Playlist(
                        id=3,
                        migration_id=2,
                        source_playlist_id="9",
                        name="unrelated",
                        status="FETCHED",
                    ),
                ]
            )
            session.flush()
            for playlist_id, tracks in (
                (1, [1, 2, 3, 4, 5, 6, 7, 8, None]),
                (2, [1, 5, 8]),
                (3, [1]),
            ):
                session.add_all(
                    PlaylistItem(
                        playlist_id=playlist_id, position=index, track_id=track
                    )
                    for index, track in enumerate(tracks)
                )
            session.add_all(
                [
                    Match(
                        id=i,
                        migration_id=1,
                        track_id=i,
                        status="MATCHED",
                        target_track_id=target,
                        candidates=[
                            {
                                "name": "private-candidate",
                                "uri": f"spotify:track:{target}",
                            }
                        ],
                    )
                    for i, target in [
                        (1, TARGET_A),
                        (2, TARGET_A),
                        (3, TARGET_B),
                        (7, "C" * 22),
                        (8, "D" * 22),
                    ]
                ]
                + [
                    Match(
                        id=4,
                        migration_id=1,
                        track_id=4,
                        status="SKIPPED",
                        manually_selected=True,
                    ),
                    Match(id=5, migration_id=1, track_id=5, status="NOT_FOUND"),
                    Match(
                        id=6,
                        migration_id=1,
                        track_id=6,
                        status="ERROR",
                        error_message="spotify_unavailable",
                    ),
                ]
            )
            session.flush()
            migration = session.get_one(Migration, 1)
            plan, _ = build_import_plan(session, migration, copy_likes_to_playlist=True)
            migration.confirmed_import = ConfirmedImport(
                preview_token=preview_token(plan), plan=plan
            ).model_dump(mode="json")
            session.add_all(
                [
                    ImportItem(
                        migration_id=1,
                        match_id=1,
                        track_uri=f"spotify:track:{TARGET_A}",
                        status="ALREADY_SAVED",
                        initially_saved=True,
                    ),
                    ImportItem(
                        migration_id=1,
                        match_id=3,
                        track_uri=f"spotify:track:{TARGET_B}",
                        status="CONFIRMED_AFTER_ATTEMPT",
                        initially_saved=False,
                        save_attempts=1,
                    ),
                    ImportItem(
                        migration_id=1,
                        match_id=7,
                        track_uri=f"spotify:track:{'C' * 22}",
                        status="IN_FLIGHT",
                        initially_saved=False,
                        save_attempts=1,
                        error_message="spotify_write_outcome_unknown",
                    ),
                    ImportItem(
                        migration_id=1,
                        match_id=1,
                        target_playlist_id=TARGET,
                        source_position=0,
                        target_position=0,
                        track_uri=f"spotify:track:{TARGET_A}",
                        status="SAVED",
                        save_attempts=1,
                    ),
                    ImportItem(
                        migration_id=1,
                        match_id=2,
                        target_playlist_id=TARGET,
                        source_position=1,
                        target_position=1,
                        track_uri=f"spotify:track:{TARGET_A}",
                        status="SAVED",
                        save_attempts=1,
                    ),
                ]
            )
        yield client


def test_partial_report_counts_unique_sources_and_positions_per_destination(
    api: TestClient, upstream: Mock
) -> None:
    result = api.get(REPORT)
    assert result.status_code == 200 and result.headers["cache-control"] == "no-store"
    report = result.json()
    assert report["status"] == "FAILED"
    assert report["error"] == "spotify_timeout"
    assert report["unique_source_tracks"] == 8
    assert report["source_positions"] == 12
    assert report["unidentified_source_positions"] == 1
    assert report["destination_positions"] == 21
    assert report["counts"] == {
        "added": 3,
        "already_present": 1,
        "skipped": 5,
        "not_found": 3,
        "errors": 5,
        "pending": 4,
    }
    likes, copied, unresolved = report["destinations"]
    assert likes["kind"] == "liked_songs" and likes["playlist_url"] is None
    assert copied["playlist_url"] == f"https://open.spotify.com/playlist/{TARGET}"
    assert unresolved["counts"]["errors"] == 2
    for destination in report["destinations"]:
        assert sum(destination["counts"].values()) == destination["total_positions"]
    rows = report["positions"]["items"]
    assert (
        next(row for row in rows if row["reason"] == "duplicate_liked_target")[
            "source_position"
        ]
        == 1
    )
    assert any(row["journal_status"] == "CONFIRMED_AFTER_ATTEMPT" for row in rows)
    assert any(row["reason"] == "spotify_write_outcome_unknown" for row in rows)

    added = api.get(
        REPORT, params={"outcome": "added", "q": "PRIVATE-SOURCE", "limit": 1}
    ).json()
    assert added["positions"]["total"] == 1
    assert added["positions"]["items"][0]["target_position"] == 0
    assert added["counts"] == report["counts"]
    assert api.get("/api/migrations/999/report").status_code == 404
    upstream.assert_not_called()


def test_exports_only_allowed_operational_fields(
    api: TestClient, upstream: Mock
) -> None:
    report = api.get(REPORT).json()
    json_export = api.get(EXPORT, params={"format": "json"})
    csv_export = api.get(EXPORT, params={"format": "csv"})
    assert (
        json_export.headers["content-disposition"]
        == 'attachment; filename="migration-1.json"'
    )
    assert (
        csv_export.headers["content-disposition"]
        == 'attachment; filename="migration-1.csv"'
    )
    assert csv_export.headers["content-type"].startswith("text/csv")
    for result in (json_export, csv_export):
        for private in (
            SECRET,
            ACCOUNT,
            TITLE,
            TARGET,
            TARGET_A,
            "private-candidate",
            "private-likes",
            "spotify_timeout",
        ):
            assert private not in result.text
    data = json_export.json()
    assert set(data) == {
        "migration_id",
        "status",
        "unique_source_tracks",
        "source_positions",
        "unidentified_source_positions",
        "destination_positions",
        "counts",
        "destinations",
    }
    assert data["counts"] == report["counts"]
    assert set(data["destinations"][0]) == {
        "playlist_id",
        "kind",
        "total_positions",
        "counts",
    }
    summary, *destinations = list(csv.DictReader(io.StringIO(csv_export.text)))
    assert summary["scope"] == "migration" and summary["unique_source_tracks"] == "8"
    assert len(destinations) == 3
    for category, count in data["counts"].items():
        assert (
            int(summary[category])
            == count
            == sum(int(row[category]) for row in destinations)
        )
    assert api.get(EXPORT, params={"format": "xml"}).status_code == 422
    upstream.assert_not_called()


def test_draft_and_cancelled_reports_are_read_only(
    api: TestClient, upstream: Mock
) -> None:
    url = "/api/migrations/2/report"
    draft = api.get(url).json()
    assert draft["status"] == "CREATED"
    assert draft["counts"]["pending"] == 1
    assert api.post("/api/migrations/2/cancel").status_code == 200
    cancelled = api.get(url).json()
    assert cancelled["status"] == "CANCELLED"
    assert cancelled["counts"]["skipped"] == 1
    assert cancelled["positions"]["items"][0]["reason"] == "migration_cancelled"
    upstream.assert_not_called()


def test_removing_one_history_cleans_its_journal_and_preserves_shared_tracks(
    api: TestClient, upstream: Mock
) -> None:
    page = api.get("/api/migrations", params={"limit": 1}).json()
    assert page["total"] == 2 and page["items"][0]["id"] == 2
    assert api.delete("/api/migrations/1").status_code == 204
    assert api.delete("/api/migrations/1").status_code == 404
    assert api.get(REPORT).status_code == 404
    assert api.get(EXPORT).status_code == 404
    with Session(api.app.state.database_engine) as session:
        assert session.scalars(select(Track.id)).all() == [1]
        assert session.scalars(select(Migration.id)).all() == [2]
        assert session.scalars(select(Playlist.id)).all() == [3]
        assert not session.scalars(select(Match.id)).all()
        assert not session.scalars(select(ImportItem.id)).all()
    assert len(api.get("/api/connections").json()) == 4
    upstream.assert_not_called()


def test_disconnecting_removes_associated_history_and_leaves_other_accounts(
    api: TestClient, upstream: Mock
) -> None:
    assert api.delete("/api/connections/2").status_code == 204
    assert api.get(REPORT).status_code == 404
    assert api.get("/api/connections/2/profile").status_code == 404
    assert {row["id"] for row in api.get("/api/connections").json()} == {1, 3, 4}
    assert [row["id"] for row in api.get("/api/migrations").json()["items"]] == [2]
    upstream.assert_not_called()


def test_full_cleanup_preserves_schema_and_invalidates_pending_oauth(
    api: TestClient, upstream: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    login = api.get("/api/auth/spotify", follow_redirects=False)
    state = parse_qs(urlsplit(login.headers["location"]).query)["state"][0]
    monkeypatch.delenv("ENCRYPTION_KEY")
    assert api.delete("/api/data").status_code == 204
    assert api.delete("/api/data").status_code == 204
    assert api.get("/api/connections").json() == []
    assert api.get("/api/migrations").json()["total"] == 0
    callback = api.get(
        "/api/auth/spotify/callback", params={"state": state, "code": "test-code"}
    )
    assert callback.status_code == 400
    assert callback.json()["error"]["code"] == "spotify_invalid_state"
    engine = api.app.state.database_engine
    with Session(engine) as session:
        for model in (
            Connection,
            Migration,
            Track,
            Playlist,
            PlaylistItem,
            Match,
            ImportItem,
        ):
            assert session.scalar(select(func.count()).select_from(model)) == 0
        assert (
            session.connection().exec_driver_sql("PRAGMA foreign_key_check").all() == []
        )
        assert (
            session.connection()
            .exec_driver_sql("SELECT version_num FROM alembic_version")
            .scalar_one()
            == "0017"
        )
    upstream.assert_not_called()


def test_disconnect_waits_for_in_flight_work_and_stops_further_requests(
    api: TestClient, upstream: Mock, wait_for_migration
) -> None:
    reading, release = Event(), Event()

    def search(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET" and request.url.path == "/v1/search"
        reading.set()
        assert release.wait(5)
        return httpx.Response(200, json={"tracks": {"items": [], "next": None}})

    upstream.side_effect = search
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            assert api.post("/api/migrations/2/start").status_code == 202
            assert reading.wait(3)
            deleting = pool.submit(api.delete, "/api/connections/4")
            wait_for_migration(api, 2, "CANCELLED")
            assert not deleting.done()
        finally:
            release.set()
        assert deleting.result(timeout=3).status_code == 204
    assert api.get("/api/migrations/2").status_code == 404
    assert api.get("/api/connections/4/profile").status_code == 404
    assert api.get(REPORT).status_code == 200
    upstream.assert_called_once()


def test_disconnecting_one_account_does_not_wait_for_an_unrelated_search(
    api: TestClient, upstream: Mock, wait_for_migration
) -> None:
    reading, release = Event(), Event()

    def search(_request: httpx.Request) -> httpx.Response:
        reading.set()
        assert release.wait(5)
        return httpx.Response(200, json={"tracks": {"items": [], "next": None}})

    upstream.side_effect = search
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            assert api.post("/api/migrations/2/start").status_code == 202
            assert reading.wait(3)
            deleting = pool.submit(api.delete, "/api/connections/2")
            assert deleting.result(timeout=3).status_code == 204
            assert api.get("/api/migrations/2").json()["status"] == "MATCHING"
        finally:
            release.set()
    wait_for_migration(api, 2, "AWAITING_REVIEW")
    assert api.get(REPORT).status_code == 404
    assert upstream.call_args.args[0].method == "GET"


def test_active_migration_is_included_independently_of_history_page(
    api: TestClient,
) -> None:
    with api.app.state.migration_worker.write() as session:
        session.get_one(Migration, 1).status = "PAUSED"
    history = api.get("/api/migrations", params={"limit": 1}).json()
    assert history["items"][0]["id"] == 2
    assert history["active"]["id"] == 1
    assert history["active"]["status"] == "PAUSED"


def test_import_progress_keeps_pending_positions_after_cancellation(
    api: TestClient, upstream: Mock
) -> None:
    path = "/api/migrations/1/progress"
    report = api.get(REPORT).json()
    progress = api.get(path).json()
    assert progress["phase"] == "IMPORTING"
    assert progress["error"] == "spotify_timeout"
    assert progress["import_counts"] == report["counts"]
    assert (progress["processed"], progress["total"]) == (17, 21)

    assert api.post("/api/migrations/1/cancel").status_code == 200
    cancelled = api.get(path).json()
    assert cancelled["status"] == "CANCELLED"
    assert cancelled["import_counts"] == progress["import_counts"]
    assert (cancelled["processed"], cancelled["total"]) == (17, 21)
    assert api.get(REPORT).json()["counts"]["pending"] == 0
    upstream.assert_not_called()


def test_cleanup_scope_counts_linked_history_without_changing_stored_data(
    api: TestClient, upstream: Mock
) -> None:
    scope = api.get("/api/data")
    assert scope.status_code == 200 and scope.headers["cache-control"] == "no-store"
    assert scope.json() == {"connections": 4, "migrations": 2}
    for connection_id in (1, 2):
        linked = api.get("/api/data", params={"connection_id": connection_id})
        assert linked.json() == {"connections": 1, "migrations": 1}
    missing = api.get("/api/data", params={"connection_id": 999})
    assert missing.status_code == 404
    assert missing.json() == {"error": {"code": "connection_not_found"}}
    assert api.get("/api/data", params={"connection_id": 0}).status_code == 422
    assert api.get(REPORT).status_code == 200
    assert len(api.get("/api/connections").json()) == 4

    assert api.delete("/api/connections/2").status_code == 204
    assert api.get("/api/data").json() == {"connections": 3, "migrations": 1}
    assert api.get("/api/data", params={"connection_id": 1}).json() == {
        "connections": 1,
        "migrations": 0,
    }
    assert api.get("/api/data", params={"connection_id": 2}).status_code == 404
    upstream.assert_not_called()


def test_mvp_journal_survives_upgrade_without_replaying_writes(api, upstream):
    # Recreate the legacy columns on this synthetic fixture with the worker stopped.
    api.app.state.migration_worker.close()
    config = Config(str(ALEMBIC_INI))
    command.downgrade(config, "0008")
    command.upgrade(config, "head")
    with TestClient(create_app()) as restarted:
        report = restarted.get(REPORT).json()
        rows = report["positions"]["items"]
        assert report["status"] == "FAILED"
        assert report["counts"]["added"] == 3
        assert any(row["journal_status"] == "IN_FLIGHT" for row in rows)
        assert any(row["journal_status"] == "CONFIRMED_AFTER_ATTEMPT" for row in rows)
        assert sorted(
            row["target_position"]
            for row in rows
            if row["journal_status"] == "SAVED" and row["target_position"] is not None
        ) == [0, 1]
        assert (
            restarted.get(EXPORT, params={"format": "json"}).json()["counts"]
            == report["counts"]
        )
    upstream.assert_not_called()
