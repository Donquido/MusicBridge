from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from time import time
from unittest.mock import Mock

import httpx
import pytest
from alembic import command
from alembic.config import Config
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select
from sqlalchemy.orm import Session

from app.database.engine import create_database_engine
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

ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"
PREVIEW = "/api/migrations/1/preview"
IMPORT = "/api/migrations/1/import"
JOURNAL = f"{IMPORT}/items"
CONTAINS = "/v1/me/library/contains"
SAVE = "/v1/me/library"


def uri(track_index: int) -> str:
    return f"spotify:track:{track_index:022d}"


def uris(request: httpx.Request) -> list[str]:
    return request.url.params["uris"].split(",")


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> Mock:
    handler = Mock(side_effect=AssertionError("Unexpected Spotify request"))

    def send(_client, request, **_kwargs):
        return httpx.MockTransport(handler).handle_request(request)

    monkeypatch.setattr(httpx.Client, "send", send)
    return handler


@pytest.fixture
def database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, upstream: Mock) -> Config:
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'likes.db'}")
    monkeypatch.setenv("APP_PORT", "8080")
    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "mock-client")
    monkeypatch.setenv("SPOTIFY_REDIRECT_URI", "")
    monkeypatch.setenv("HTTP_MAX_RETRIES", "0")
    monkeypatch.setenv("ENCRYPTION_KEY", Fernet.generate_key().decode())
    config = Config(str(ALEMBIC_INI))
    command.upgrade(config, "head")
    return config


@pytest.fixture
def api(database: Config) -> Iterator[TestClient]:
    with TestClient(create_app()) as client:
        yield client


def seed(
    api: TestClient, targets: list[int], *, include_playlist: bool = False
) -> None:
    with api.app.state.migration_worker.write() as session:
        create_connection(
            session, provider="yandex", external_user_id="source", credentials=b"mock"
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
            external_user_id="target",
            credentials=tokens.model_dump_json().encode(),
        )
        session.flush()
        session.add(
            Migration(
                id=1,
                source_connection_id=1,
                target_connection_id=2,
                status="AWAITING_REVIEW",
            )
        )
        session.flush()
        session.add(
            Playlist(
                id=1,
                migration_id=1,
                source_playlist_id="liked_tracks",
                name="Мне нравится",
                status="FETCHED",
            )
        )
        if include_playlist:
            session.add(
                Playlist(
                    id=2,
                    migration_id=1,
                    source_playlist_id="8",
                    name="List",
                    status="FETCHED",
                )
            )
        session.add_all(
            Track(id=i, provider="yandex", source_id=str(i), title=f"Source {i}")
            for i in range(1, len(targets) + 1)
        )
        session.flush()
        for i, target in enumerate(targets, start=1):
            session.add(
                Match(
                    id=i,
                    migration_id=1,
                    track_id=i,
                    status="MATCHED",
                    target_track_id=f"{target:022d}",
                )
            )
            session.add(PlaylistItem(playlist_id=1, track_id=i, position=i - 1))
        if include_playlist and targets:
            session.add(PlaylistItem(playlist_id=2, track_id=1, position=0))


def confirmation(api: TestClient, *, copy: bool = False) -> dict:
    response = api.get(PREVIEW, params={"copy_likes_to_playlist": copy})
    assert response.status_code == 200 and response.json()["can_confirm"]
    return {
        "preview_token": response.json()["preview_token"],
        "copy_likes_to_playlist": copy,
    }


def journal(api: TestClient) -> dict:
    reply = api.get(JOURNAL, params={"limit": 100})
    assert reply.status_code == 200
    return reply.json()


def test_confirmation_queues_unique_uris_and_uses_batches_of_40_and_1(
    api: TestClient, upstream: Mock, wait_for_migration
) -> None:
    seed(api, [*range(1, 42), 1])
    payload = confirmation(api)
    assert journal(api)["total"] == 0
    assert (
        api.post(IMPORT, json={**payload, "preview_token": "0" * 64}).status_code == 409
    )
    upstream.assert_not_called()

    upstream.side_effect = [
        httpx.Response(200, json=[False] * 40),
        httpx.Response(200),
        httpx.Response(200, json=[False]),
        httpx.Response(200),
    ]
    reply = api.post(IMPORT, json=payload)
    assert reply.status_code == 200 and reply.json()["status"] == "IMPORTING"
    wait_for_migration(api, 1, "COMPLETED")
    requests = [item.args[0] for item in upstream.call_args_list]
    assert [(req.method, req.url.path, len(uris(req))) for req in requests] == [
        ("GET", CONTAINS, 40),
        ("PUT", SAVE, 40),
        ("GET", CONTAINS, 1),
        ("PUT", SAVE, 1),
    ]
    assert uris(requests[0]) == uris(requests[1]) == [uri(i) for i in range(1, 41)]
    assert uris(requests[2]) == uris(requests[3]) == [uri(41)]
    assert not any(req.content for req in requests)
    log = journal(api)
    assert log["total"] == 41 and log["counts"] == {"SAVED": 41}
    assert [row["batch_index"] for row in log["items"]] == [0] * 40 + [1]
    assert all(row["save_attempts"] == 1 and row["imported_at"] for row in log["items"])
    assert api.post(IMPORT, json=payload).json()["status"] == "COMPLETED"
    stats = api.get("/api/migrations/1/progress").json()["spotify_usage"]
    assert stats["total"] == upstream.call_count
    assert stats["operations"]["library"] == stats["operations"]["write"] == 2
    assert upstream.call_count == 4


def test_preexisting_likes_are_skipped_before_creating_the_planned_playlists(
    api: TestClient, upstream: Mock, wait_for_migration, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "app.services.migration_worker.run_playlist_filling",
        lambda *args, **kwargs: True,
    )
    seed(api, [1, 2, 1], include_playlist=True)
    payload = confirmation(api, copy=True)
    upstream.side_effect = [
        httpx.Response(200, json=[True, False]),
        httpx.Response(200),
        httpx.Response(201, json={"id": "P" * 22}),
        httpx.Response(201, json={"id": "Q" * 22}),
    ]
    assert api.post(IMPORT, json=payload).status_code == 200
    wait_for_migration(api, 1, "COMPLETED")
    log = journal(api)
    assert log["counts"] == {"ALREADY_SAVED": 1, "SAVED": 1}
    existing, added = log["items"]
    assert existing["initially_saved"] is True
    assert existing["save_attempts"] == 0 and existing["imported_at"] is None
    assert added["initially_saved"] is False
    requests = [call.args[0] for call in upstream.call_args_list]
    assert uris(requests[1]) == [uri(2)]
    assert [req.url.path for req in requests[2:]] == ["/v1/me/playlists"] * 2
    assert api.post(IMPORT, json=payload).json()["status"] == "COMPLETED"
    assert upstream.call_count == 4


@pytest.mark.parametrize(
    "failure", [httpx.ReadTimeout("Lost response"), httpx.Response(503)]
)
def test_lost_acknowledgement_is_reconciled_without_another_put(
    api: TestClient,
    upstream: Mock,
    wait_for_migration,
    failure: httpx.Response | Exception,
) -> None:
    seed(api, [1, 2])
    upstream.side_effect = [
        httpx.Response(200, json=[True, False]),
        failure,
        httpx.Response(200, json=[True]),
    ]
    assert api.post(IMPORT, json=confirmation(api)).status_code == 200
    wait_for_migration(api, 1, "COMPLETED")
    log = journal(api)
    stats = api.get("/api/migrations/1/progress").json()["spotify_usage"]
    assert stats["total"] == upstream.call_count == 3
    assert stats["operations"]["library"] == 2 and stats["operations"]["write"] == 1
    assert log["counts"] == {"ALREADY_SAVED": 1, "CONFIRMED_AFTER_ATTEMPT": 1}
    assert log["items"][1]["initially_saved"] is False
    requests = [item.args[0] for item in upstream.call_args_list]
    assert [req.method for req in requests] == ["GET", "PUT", "GET"]
    assert uris(requests[1]) == uris(requests[2]) == [uri(2)]


def test_partial_reconciliation_preserves_results_and_retry_sends_only_missing(
    api: TestClient, upstream: Mock, wait_for_migration
) -> None:
    seed(api, [1, 2, 3])
    upstream.side_effect = [
        httpx.Response(200, json=[True, False, False]),
        httpx.ReadTimeout("Lost response"),
        httpx.Response(200, json=[True, False]),
    ]
    payload = confirmation(api)
    assert api.post(IMPORT, json=payload).status_code == 200
    failed = wait_for_migration(api, 1, "FAILED")
    assert failed["error"] == "spotify_write_outcome_unknown"
    assert journal(api)["counts"] == {
        "ALREADY_SAVED": 1,
        "CONFIRMED_AFTER_ATTEMPT": 1,
        "IN_FLIGHT": 1,
    }
    assert api.post(IMPORT, json=payload).json()["status"] == "FAILED"
    assert upstream.call_count == 3

    upstream.side_effect = [httpx.Response(200, json=[False]), httpx.Response(200)]
    assert api.post("/api/migrations/1/retry").status_code == 202
    wait_for_migration(api, 1, "COMPLETED")
    assert [uris(item.args[0]) for item in upstream.call_args_list[-2:]] == [
        [uri(3)],
        [uri(3)],
    ]
    assert [row["save_attempts"] for row in journal(api)["items"]] == [0, 1, 2]


def test_restart_reconciles_durable_in_flight_items_before_writing(
    api: TestClient, upstream: Mock, wait_for_migration, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(api, [1, 2, 3])
    # Stop at the durable boundary and reproduce the on-disk state left by a killed process.
    worker = api.app.state.migration_worker
    with monkeypatch.context() as silent:
        silent.setattr(worker, "wake", lambda: None)
        assert api.post(IMPORT, json=confirmation(api)).status_code == 200
    with worker.write() as session:
        first, *attempted = session.scalars(
            select(ImportItem).order_by(ImportItem.id)
        ).all()
        first.initially_saved, first.status = True, "ALREADY_SAVED"
        for item in attempted:
            item.initially_saved, item.status, item.save_attempts = (
                False,
                "IN_FLIGHT",
                1,
            )
    worker.close()
    upstream.assert_not_called()

    with TestClient(create_app()) as restarted:
        assert restarted.get("/api/migrations/1").json()["status"] == "PAUSED"
        upstream.side_effect = [
            httpx.Response(200, json=[True, False]),
            httpx.Response(200),
        ]
        assert restarted.post("/api/migrations/1/resume").status_code == 202
        wait_for_migration(restarted, 1, "COMPLETED")
        requests = [item.args[0] for item in upstream.call_args_list]
        assert [(req.method, uris(req)) for req in requests] == [
            ("GET", [uri(2), uri(3)]),
            ("PUT", [uri(3)]),
        ]
        rows = journal(restarted)["items"]
        assert [row["status"] for row in rows] == [
            "ALREADY_SAVED",
            "CONFIRMED_AFTER_ATTEMPT",
            "SAVED",
        ]
        assert [row["initially_saved"] for row in rows] == [True, False, False]


def test_quota_on_write_persists_wait_and_resume_rechecks_membership(
    api: TestClient, upstream: Mock, wait_for_migration
) -> None:
    seed(api, [1])
    upstream.side_effect = [
        httpx.Response(200, json=[False]),
        httpx.Response(429, json={"error": {"reason": "QUOTA_EXCEEDED"}}),
    ]
    assert api.post(IMPORT, json=confirmation(api)).status_code == 200
    assert (
        wait_for_migration(api, 1, "WAITING_QUOTA")["error"] == "spotify_quota_exceeded"
    )
    assert journal(api)["items"][0]["error"] == "spotify_quota_exceeded"
    assert upstream.call_count == 2
    upstream.side_effect = [httpx.Response(200, json=[True])]
    assert api.post("/api/migrations/1/resume").status_code == 202
    wait_for_migration(api, 1, "COMPLETED")
    assert upstream.call_count == 3
    assert upstream.call_args.args[0].method == "GET"


@pytest.mark.parametrize("reply", [[False], [True, "false"]])
def test_bad_contains_response_never_reaches_save(
    api: TestClient, upstream: Mock, wait_for_migration, reply: list
) -> None:
    seed(api, [1, 2])
    upstream.side_effect = [httpx.Response(200, json=reply)]
    assert api.post(IMPORT, json=confirmation(api)).status_code == 200
    assert wait_for_migration(api, 1, "FAILED")["error"] == "spotify_invalid_response"
    assert journal(api)["counts"] == {"PENDING": 2}
    assert upstream.call_count == 1


def test_repeat_confirmation_during_write_uses_same_journal(
    api: TestClient, upstream: Mock, wait_for_migration
) -> None:
    seed(api, [1])
    payload = confirmation(api)
    writing, release = Event(), Event()

    def reply(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=[False])
        writing.set()
        assert release.wait(5)
        return httpx.Response(200)

    upstream.side_effect = reply
    try:
        assert api.post(IMPORT, json=payload).status_code == 200
        assert writing.wait(3)
        row = journal(api)["items"][0]
        assert row["status"] == "IN_FLIGHT" and row["initially_saved"] is False
        with ThreadPoolExecutor(max_workers=2) as pool:
            result = list(
                pool.map(lambda _: api.post(IMPORT, json=payload).json(), [1, 2])
            )
        assert all(reply["status"] == "IMPORTING" for reply in result)
        assert journal(api)["total"] == 1
    finally:
        release.set()
    wait_for_migration(api, 1, "COMPLETED")
    assert upstream.call_count == 2


def test_changed_spotify_account_cannot_resume_a_confirmed_plan(
    api: TestClient, upstream: Mock, wait_for_migration, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(api, [1])
    worker = api.app.state.migration_worker
    with monkeypatch.context() as silent:
        silent.setattr(worker, "wake", lambda: None)
        assert api.post(IMPORT, json=confirmation(api)).status_code == 200
    with worker.write() as session:
        session.get_one(Connection, 2).external_user_id = "another-account"
    worker.wake()
    assert wait_for_migration(api, 1, "FAILED")["error"] == "spotify_reauthorize"
    upstream.assert_not_called()
    assert journal(api)["counts"] == {"PENDING": 1}


def test_0006_adds_importing_to_the_active_slot(database: Config) -> None:
    engine = create_database_engine()
    try:
        indexes = inspect(engine).get_indexes("import_items")
        assert "uq_import_items_liked_uri" in {index["name"] for index in indexes}
        command.check(database)
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "INSERT INTO connections (provider, external_user_id, encrypted_credentials) "
                "VALUES ('yandex', 'y', X'01'), ('spotify', 's', X'02')"
            )
            connection.exec_driver_sql(
                "INSERT INTO migrations (source_connection_id, target_connection_id, status, options) "
                "VALUES (1, 2, 'IMPORTING', '{}')"
            )
            assert (
                connection.exec_driver_sql(
                    "SELECT active_slot FROM migrations"
                ).scalar_one()
                == 1
            )
    finally:
        engine.dispose()


def test_0006_preserves_rows_in_the_original_import_items_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'legacy.db'}")
    config = Config(str(ALEMBIC_INI))
    command.upgrade(config, "0005")
    engine = create_database_engine()
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TABLE import_items ("
                "id INTEGER PRIMARY KEY, migration_id INTEGER NOT NULL REFERENCES migrations(id), "
                "match_id INTEGER NOT NULL, target_playlist_id VARCHAR, source_position INTEGER, "
                "status VARCHAR NOT NULL, imported_at DATETIME, error_message VARCHAR, "
                "FOREIGN KEY (migration_id, match_id) REFERENCES matches(migration_id, id), "
                "FOREIGN KEY (migration_id, target_playlist_id) REFERENCES playlists(migration_id, target_playlist_id))"
            )
            connection.exec_driver_sql(
                "CREATE UNIQUE INDEX uq_import_items_liked_match "
                "ON import_items (migration_id, match_id) WHERE target_playlist_id IS NULL"
            )
            connection.exec_driver_sql(
                "INSERT INTO connections (provider, external_user_id, encrypted_credentials) "
                "VALUES ('yandex', 'y', X'01'), ('spotify', 's', X'02')"
            )
            connection.exec_driver_sql(
                "INSERT INTO migrations (source_connection_id, target_connection_id, status, options) "
                "VALUES (1, 2, 'CREATED', '{}')"
            )
            connection.exec_driver_sql(
                "INSERT INTO tracks (provider, source_id, title, artists, metadata) "
                "VALUES ('yandex', 'old', 'Old track', '[]', '{}')"
            )
            connection.exec_driver_sql(
                "INSERT INTO matches (migration_id, track_id, status, candidates, manually_selected) "
                "VALUES (1, 1, 'MATCHED', '[]', 0)"
            )
            connection.exec_driver_sql(
                "INSERT INTO import_items (migration_id, match_id, status) VALUES (1, 1, 'IMPORTED')"
            )
        command.upgrade(config, "head")
        with Session(engine) as session:
            legacy = session.get_one(ImportItem, 1)
            assert legacy.status == "IMPORTED" and legacy.match_id == 1
            assert legacy.track_uri is None and legacy.initially_saved is None
            assert legacy.save_attempts == 0
    finally:
        engine.dispose()


def test_repeating_a_confirmation_created_before_task_15_starts_likes(
    api: TestClient, upstream: Mock, wait_for_migration, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(api, [1])
    payload = confirmation(api)
    with monkeypatch.context() as old_behavior:
        old_behavior.setattr(
            "app.api.migrations.queue_liked_import", lambda *args: False
        )
        assert api.post(IMPORT, json=payload).json()["status"] == "READY"
    upstream.assert_not_called()
    upstream.side_effect = [httpx.Response(200, json=[True])]
    assert api.post(IMPORT, json=payload).json()["status"] == "IMPORTING"
    wait_for_migration(api, 1, "COMPLETED")
    assert journal(api)["counts"] == {"ALREADY_SAVED": 1}
    upstream.assert_called_once()


def test_save_refreshes_once_after_a_definitive_token_rejection(
    api: TestClient, upstream: Mock, wait_for_migration
) -> None:
    seed(api, [1])
    upstream.side_effect = [
        httpx.Response(200, json=[False]),
        httpx.Response(401),
        httpx.Response(
            200,
            json={
                "access_token": "new-access",
                "token_type": "Bearer",
                "expires_in": 3600,
            },
        ),
        httpx.Response(200, json={"account_id": "target"}),
        httpx.Response(200),
    ]
    assert api.post(IMPORT, json=confirmation(api)).status_code == 200
    wait_for_migration(api, 1, "COMPLETED")
    requests = [item.args[0] for item in upstream.call_args_list]
    assert [(req.method, req.url.path) for req in requests] == [
        ("GET", CONTAINS),
        ("PUT", SAVE),
        ("POST", "/api/token"),
        ("GET", "/v1/me"),
        ("PUT", SAVE),
    ]
    assert requests[-1].headers["Authorization"] == "Bearer new-access"
    assert journal(api)["counts"] == {"SAVED": 1}
