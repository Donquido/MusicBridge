import json
from collections.abc import Iterator
from datetime import UTC, datetime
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
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.models import Migration, Playlist
from app.database.queries import create_connection
from app.main import create_app
from app.providers.spotify import Tokens

ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"
PREVIEW = "/api/migrations/1/preview"
IMPORT = "/api/migrations/1/import"
MIGRATION = "/api/migrations/1"
RESOLVE = f"{MIGRATION}/playlists/1/resolve"
WAITING = "WAITING_PLAYLIST_RESOLUTION"
TARGET = "A" * 22
OTHER = "B" * 22
OWNER = "legacy-owner-id"


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> Mock:
    handler = Mock(side_effect=AssertionError("Unexpected Spotify request"))

    def send(_client, request, **_kwargs):
        assert request.url.host == "api.spotify.com"
        return httpx.MockTransport(handler).handle_request(request)

    monkeypatch.setattr(httpx.Client, "send", send)
    return handler


@pytest.fixture
def api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, upstream: Mock
) -> Iterator[TestClient]:
    # Isolate playlist creation, including the manual resolution commands.
    monkeypatch.setattr(
        "app.services.migration_worker.run_playlist_filling",
        lambda *args, **kwargs: True,
    )
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'create.db'}")
    monkeypatch.setenv("APP_PORT", "8080")
    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "mock-client")
    monkeypatch.setenv("SPOTIFY_REDIRECT_URI", "")
    monkeypatch.setenv("HTTP_MAX_RETRIES", "0")
    monkeypatch.setenv("ENCRYPTION_KEY", Fernet.generate_key().decode())
    command.upgrade(Config(str(ALEMBIC_INI)), "head")
    with TestClient(create_app()) as client:
        with client.app.state.migration_worker.write() as session:
            create_connection(
                session,
                provider="yandex",
                external_user_id="source",
                credentials=b"mock",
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
                external_user_id="target-account",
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
        yield client


def seed(api: TestClient, *descriptions: str | None) -> None:
    with api.app.state.migration_worker.write() as session:
        session.add_all(
            Playlist(
                id=index,
                migration_id=1,
                source_playlist_id=str(index),
                status="FETCHED",
                name="Одинаковое название",
                description=description,
            )
            for index, description in enumerate(descriptions, start=1)
        )


def confirmation(api: TestClient) -> dict:
    response = api.get(PREVIEW)
    assert response.status_code == 200 and response.json()["can_confirm"]
    return {"preview_token": response.json()["preview_token"]}


def created(playlist_id: str) -> httpx.Response:
    return httpx.Response(201, json={"id": playlist_id, "public": False})


def spotify_profile() -> httpx.Response:
    return httpx.Response(200, json={"account_id": "target-account", "id": OWNER})


def spotify_playlist(
    *, playlist_id: str = TARGET, public: bool = False, owner: str = OWNER
) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": playlist_id,
            "public": public,
            "name": "Одинаковое название",
            "owner": {"id": owner},
        },
    )


def manual_confirmation(playlist_id: str = TARGET) -> dict:
    return {
        "action": "confirm",
        "target_playlist_id": playlist_id,
        "created_by_attempt": True,
    }


def test_creation_persists_attempt_then_sends_exact_metadata_once_per_destination(
    api: TestClient, upstream: Mock, wait_for_migration
) -> None:
    descriptions = ["", "Длинное описание 🎧 " * 120, None]
    ids = [TARGET, OTHER, "C" * 22]
    seed(api, *descriptions)
    payload = confirmation(api)
    upstream.assert_not_called()
    assert api.post(IMPORT, json={"preview_token": "0" * 64}).status_code == 409
    upstream.assert_not_called()

    def create(request: httpx.Request) -> httpx.Response:
        index = upstream.call_count - 1
        assert request.method == "POST"
        assert request.url.path == "/v1/me/playlists"
        expected = {"name": "Одинаковое название", "public": False}
        if descriptions[index] is not None:
            expected["description"] = descriptions[index]
        assert json.loads(request.content) == expected
        with Session(api.app.state.database_engine) as session:
            row = session.get_one(Playlist, index + 1)
            assert row.creation_status == "CREATING"
            assert (
                row.creation_attempted_at is not None and row.target_playlist_id is None
            )
        return created(ids[index])

    upstream.side_effect = create
    assert api.post(IMPORT, json=payload).json()["status"] == "IMPORTING"
    result = wait_for_migration(api, 1, "COMPLETED")
    assert [row["creation_status"] for row in result["collections"]] == ["CREATED"] * 3
    assert [row["target_playlist_id"] for row in result["collections"]] == ids
    assert (
        result["collections"][0]["target_playlist_url"]
        == f"https://open.spotify.com/playlist/{TARGET}"
    )
    assert api.post(IMPORT, json=payload).json()["status"] == "COMPLETED"
    assert upstream.call_count == 3


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ReadTimeout("Lost response"),
        httpx.Response(500),
        httpx.Response(201, json={"public": False}),
        httpx.Response(201, json={"id": TARGET, "public": True}),
    ],
)
def test_unconfirmed_response_waits_for_manual_decision_without_repeating_post(
    api: TestClient, upstream: Mock, wait_for_migration, failure
) -> None:
    seed(api, "Original", "Second")
    payload = confirmation(api)
    upstream.side_effect = [failure]
    assert api.post(IMPORT, json=payload).status_code == 200
    state = wait_for_migration(api, 1, WAITING)
    first, second = state["collections"]
    assert first["creation_status"] == "CREATE_UNCERTAIN"
    assert first["target_playlist_id"] is None
    assert first["creation_error"] == "spotify_playlist_creation_unknown"
    assert second["creation_status"] is None
    assert api.post(IMPORT, json=payload).json()["status"] == WAITING
    for action in ("resume", "retry", "pause"):
        assert api.post(f"{MIGRATION}/{action}").status_code == 409
    upstream.assert_called_once()

    upstream.side_effect = [spotify_profile(), spotify_playlist(), created(OTHER)]
    assert api.post(RESOLVE, json=manual_confirmation()).status_code == 200
    state = wait_for_migration(api, 1, "COMPLETED")
    assert [row["target_playlist_id"] for row in state["collections"]] == [
        TARGET,
        OTHER,
    ]
    requests = [item.args[0] for item in upstream.call_args_list]
    assert [(req.method, req.url.path) for req in requests] == [
        ("POST", "/v1/me/playlists"),
        ("GET", "/v1/me"),
        ("GET", f"/v1/playlists/{TARGET}"),
        ("POST", "/v1/me/playlists"),
    ]
    stats = api.get(f"{MIGRATION}/progress").json()["spotify_usage"]
    assert stats["total"] == upstream.call_count == 4
    assert stats["operations"]["verify"] == stats["operations"]["oauth"] == 1
    assert stats["operations"]["write"] == 2
    assert requests[2].url.params["fields"] == "id,owner(id),public"


def test_recovery_after_restart_stays_blocked_until_user_skips(
    api: TestClient, upstream: Mock, wait_for_migration, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(api, "Might already exist", "Later")
    worker = api.app.state.migration_worker
    payload = confirmation(api)
    with monkeypatch.context() as silent:
        silent.setattr(worker, "wake", lambda: None)
        assert api.post(IMPORT, json=payload).status_code == 200
    # Reproduce SQLite immediately after the request was journaled, with its response lost.
    with worker.write() as session:
        first = session.get_one(Playlist, 1)
        first.creation_status = "CREATING"
        first.creation_attempted_at = datetime.now(UTC).replace(tzinfo=None)
    worker.close()

    with TestClient(create_app()) as restarted:
        state = restarted.get(MIGRATION).json()
        assert state["status"] == WAITING
        assert state["collections"][0]["creation_status"] == "CREATE_UNCERTAIN"
        assert restarted.post(IMPORT, json=payload).json()["status"] == WAITING
        upstream.assert_not_called()

        upstream.side_effect = [created(OTHER)]
        assert restarted.post(RESOLVE, json={"action": "skip"}).status_code == 200
        state = wait_for_migration(restarted, 1, "COMPLETED")
        first_row, second_row = state["collections"]
        assert first_row["creation_status"] == "CREATION_SKIPPED"
        assert first_row["target_playlist_id"] is None
        assert second_row["target_playlist_id"] == OTHER
        upstream.assert_called_once()
        assert json.loads(upstream.call_args.args[0].content)["description"] == "Later"


@pytest.mark.parametrize(
    "playlist", [spotify_playlist(public=True), spotify_playlist(owner="another-owner")]
)
def test_manual_confirmation_does_not_bind_same_title_when_private_owner_check_fails(
    api: TestClient, upstream: Mock, wait_for_migration, playlist
) -> None:
    seed(api, "")
    upstream.side_effect = [
        httpx.ReadTimeout("Lost response"),
        spotify_profile(),
        playlist,
    ]
    assert api.post(IMPORT, json=confirmation(api)).status_code == 200
    wait_for_migration(api, 1, WAITING)
    assert (
        api.post(
            RESOLVE, json={"action": "confirm", "target_playlist_id": TARGET}
        ).status_code
        == 422
    )
    assert upstream.call_count == 1
    response = api.post(RESOLVE, json=manual_confirmation())
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "spotify_playlist_not_owned_private"
    state = api.get(MIGRATION).json()
    assert (
        state["status"] == WAITING
        and state["collections"][0]["target_playlist_id"] is None
    )
    assert [request.args[0].method for request in upstream.call_args_list] == [
        "POST",
        "GET",
        "GET",
    ]


def test_repeated_confirmation_while_spotify_is_creating_does_not_send_another_post(
    api: TestClient, upstream: Mock, wait_for_migration
) -> None:
    seed(api, "Original")
    creating, release = Event(), Event()
    payload = confirmation(api)

    def serve(_request):
        creating.set()
        assert release.wait(5)
        return created(TARGET)

    upstream.side_effect = serve
    try:
        assert api.post(IMPORT, json=payload).status_code == 200
        assert creating.wait(3)
        assert (
            api.get(MIGRATION).json()["collections"][0]["creation_status"] == "CREATING"
        )
        assert api.post(IMPORT, json=payload).json()["status"] == "IMPORTING"
        assert api.post(RESOLVE, json={"action": "skip"}).status_code == 409
        upstream.assert_called_once()
    finally:
        release.set()
    wait_for_migration(api, 1, "COMPLETED")
    upstream.assert_called_once()


def test_definitive_quota_rejection_can_resume_without_manual_binding(
    api: TestClient, upstream: Mock, wait_for_migration
) -> None:
    seed(api, "Original")
    upstream.side_effect = [
        httpx.Response(429, json={"error": {"reason": "QUOTA_EXCEEDED"}}),
        created(TARGET),
    ]
    assert api.post(IMPORT, json=confirmation(api)).status_code == 200
    state = wait_for_migration(api, 1, "WAITING_QUOTA")
    assert state["collections"][0]["creation_status"] == "CREATION_FAILED"
    assert api.post(f"{MIGRATION}/resume").status_code == 202
    state = wait_for_migration(api, 1, "COMPLETED")
    assert state["collections"][0]["target_playlist_id"] == TARGET
    assert upstream.call_count == 2


def test_manual_confirmation_rejects_an_id_already_bound_to_another_destination(
    api: TestClient, upstream: Mock, wait_for_migration
) -> None:
    seed(api, None, "Known destination")
    with api.app.state.migration_worker.write() as session:
        session.get_one(Playlist, 2).target_playlist_id = TARGET
    upstream.side_effect = [
        httpx.ReadTimeout("Lost response"),
        spotify_profile(),
        spotify_playlist(),
    ]
    assert api.post(IMPORT, json=confirmation(api)).status_code == 200
    wait_for_migration(api, 1, WAITING)
    response = api.post(RESOLVE, json=manual_confirmation())
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "spotify_playlist_already_bound"
    with Session(api.app.state.database_engine) as session:
        assert session.scalars(
            select(Playlist.target_playlist_id).order_by(Playlist.id)
        ).all() == [None, TARGET]


def test_failure_saving_a_created_id_leaves_the_attempt_for_manual_resolution(
    api: TestClient, upstream: Mock, wait_for_migration, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(api, "")
    upstream.side_effect = [created(TARGET)]
    monkeypatch.setattr(
        "app.services.playlist_creation.bind_created_playlist",
        Mock(side_effect=RuntimeError("Could not save confirmation")),
    )
    payload = confirmation(api)
    assert api.post(IMPORT, json=payload).status_code == 200
    state = wait_for_migration(api, 1, WAITING)
    assert state["collections"][0]["creation_status"] == "CREATE_UNCERTAIN"
    assert state["collections"][0]["target_playlist_id"] is None
    assert api.post(IMPORT, json=payload).json()["status"] == WAITING
    upstream.assert_called_once()
