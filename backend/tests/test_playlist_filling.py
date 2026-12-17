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
from sqlalchemy import select

from app.database.models import (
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
from app.services.import_plan import ConfirmedImport
from app.services.playlist_filling import _initialize_targets

ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"
PREVIEW = "/api/migrations/1/preview"
IMPORT = "/api/migrations/1/import"
MIGRATION = "/api/migrations/1"
TARGET = "A" * 22


def track_uri(number: int) -> str:
    return f"spotify:track:{number:022d}"


class SpotifyPlaylist:
    def __init__(self) -> None:
        self.contents: list[str] = []
        self.version = 0
        self.read_offsets: list[int] = []
        self.posts: list[tuple[int, list[str]]] = []
        self.library_checks: list[list[str]] = []
        self.created: list[dict] = []
        self.outcomes: list[str] = []

    @property
    def snapshot(self) -> str:
        return f"version-{self.version}"

    def respond(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        if (method, path) == ("GET", "/v1/me/library/contains"):
            self.library_checks.append(request.url.params["uris"].split(","))
            return httpx.Response(200, json=[True] * len(self.library_checks[-1]))
        if (method, path) == ("POST", "/v1/me/playlists"):
            self.created.append(json.loads(request.content))
            return httpx.Response(201, json={"id": TARGET, "public": False})
        if (method, path) == ("GET", f"/v1/playlists/{TARGET}"):
            assert request.url.params["fields"] == "snapshot_id"
            return httpx.Response(200, json={"snapshot_id": self.snapshot})
        if path != f"/v1/playlists/{TARGET}/items":
            pytest.fail(f"Unexpected Spotify operation {method} {path}")
        if method == "GET":
            offset = int(request.url.params["offset"])
            assert int(request.url.params["limit"]) == 50
            self.read_offsets.append(offset)
            entries = self.contents[offset : offset + 50]
            return httpx.Response(
                200,
                json={
                    "offset": offset,
                    "total": len(self.contents),
                    "next": "https://ignored.invalid/"
                    if offset + len(entries) < len(self.contents)
                    else None,
                    "items": [{"item": {"uri": uri}} for uri in entries],
                },
            )
        assert method == "POST"
        body = json.loads(request.content)
        position, items = body["position"], body["uris"]
        assert position == len(self.contents)
        assert 1 <= len(items) <= 100
        self.posts.append((position, items))
        outcome = self.outcomes.pop(0) if self.outcomes else "success"
        if outcome == "before":
            raise httpx.ReadTimeout("Lost response before write")
        if outcome != "missing":
            self.contents[position:position] = items
        self.version += 1
        snapshot = self.snapshot
        if outcome == "after":
            raise httpx.ReadTimeout("Lost response after write")
        if outcome == "edit":
            self.contents[0], self.contents[1] = self.contents[1], self.contents[0]
            self.version += 1
        return httpx.Response(201, json={"snapshot_id": snapshot})


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> Mock:
    handler = Mock(side_effect=AssertionError("Unexpected Spotify request"))

    def send(_client, request, **_kwargs):
        assert request.url.host == "api.spotify.com"
        return httpx.MockTransport(handler).handle_request(request)

    monkeypatch.setattr(httpx.Client, "send", send)
    return handler


@pytest.fixture
def spotify_playlist(upstream: Mock) -> SpotifyPlaylist:
    model = SpotifyPlaylist()
    upstream.side_effect = model.respond
    return model


@pytest.fixture
def api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, upstream: Mock
) -> Iterator[TestClient]:
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'fill.db'}")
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


def seed(
    api: TestClient,
    targets: list[int | None],
    *,
    liked_copy: bool = False,
    bound: bool = True,
) -> None:
    with api.app.state.migration_worker.write() as session:
        session.add(
            Playlist(
                id=1,
                migration_id=1,
                name="Source list",
                status="FETCHED",
                source_playlist_id="liked_tracks" if liked_copy else "5",
                target_playlist_id=TARGET if bound else None,
                creation_status="CREATED" if bound else None,
            )
        )
        target_ids = list(dict.fromkeys(targets))
        by_target = {target: index for index, target in enumerate(target_ids, start=1)}
        for track_id in by_target.values():
            session.add(
                Track(
                    id=track_id,
                    provider="yandex",
                    source_id=str(track_id),
                    title=f"Track {track_id}",
                )
            )
        session.flush()
        for target, track_id in by_target.items():
            session.add(
                Match(
                    id=track_id,
                    migration_id=1,
                    track_id=track_id,
                    status="SKIPPED" if target is None else "MATCHED",
                    target_track_id=None if target is None else f"{target:022d}",
                )
            )
        for index, target in enumerate(targets):
            session.add(
                PlaylistItem(playlist_id=1, track_id=by_target[target], position=index)
            )


def confirmation(api: TestClient, *, copy: bool = False) -> dict:
    response = api.get(PREVIEW, params={"copy_likes_to_playlist": copy})
    assert response.status_code == 200 and response.json()["can_confirm"]
    return {
        "preview_token": response.json()["preview_token"],
        "copy_likes_to_playlist": copy,
    }


def journal(api: TestClient, offset: int = 0) -> dict:
    result = api.get(
        f"{IMPORT}/items", params={"playlist_id": 1, "limit": 100, "offset": offset}
    )
    assert result.status_code == 200
    return result.json()


def test_fills_100_plus_1_preserving_repeats_and_source_positions(
    api: TestClient,
    spotify_playlist: SpotifyPlaylist,
    upstream: Mock,
    wait_for_migration,
) -> None:
    tracks = [*range(1, 99), None, 99, 100, 100]
    seed(api, tracks)
    payload = confirmation(api)
    upstream.assert_not_called()
    assert api.post(IMPORT, json={"preview_token": "0" * 64}).status_code == 409
    upstream.assert_not_called()

    assert api.post(IMPORT, json=payload).status_code == 200
    result = wait_for_migration(api, 1, "COMPLETED")
    assert result["collections"][0]["filled_at"] is not None
    expected = [track_uri(track) for track in tracks if track is not None]
    assert spotify_playlist.posts == [(0, expected[:100]), (100, expected[100:])]
    assert spotify_playlist.contents == expected
    assert spotify_playlist.read_offsets == [0, 0, 50, 100]
    last_first_batch, last = journal(api)["items"][-1], journal(api, 100)["items"][0]
    assert last_first_batch["uri"] == last["uri"]
    assert last_first_batch["match_id"] == last["match_id"]
    assert [last_first_batch["source_position"], last["source_position"]] == [100, 101]
    assert [last_first_batch["target_position"], last["target_position"]] == [99, 100]
    assert [last_first_batch["batch_index"], last["batch_index"]] == [0, 1]
    assert journal(api)["counts"] == {"SAVED": 101}
    called = upstream.call_count
    assert api.post(IMPORT, json=payload).json()["status"] == "COMPLETED"
    stats = api.get("/api/migrations/1/progress").json()["spotify_usage"]
    assert stats["total"] == upstream.call_count
    assert stats["operations"]["verify"] > 0 and stats["operations"]["write"] >= 2
    assert upstream.call_count == called


def test_liked_copy_uses_the_same_placement_without_deduplicating(
    api: TestClient, spotify_playlist: SpotifyPlaylist, wait_for_migration
) -> None:
    seed(api, [1, 1, None, 2], liked_copy=True, bound=False)
    assert api.post(IMPORT, json=confirmation(api, copy=True)).status_code == 200
    wait_for_migration(api, 1, "COMPLETED")
    assert spotify_playlist.library_checks == [[track_uri(1), track_uri(2)]]
    assert spotify_playlist.created == [{"name": "Source list", "public": False}]
    assert spotify_playlist.posts == [(0, [track_uri(1), track_uri(1), track_uri(2)])]
    assert journal(api)["counts"] == {"SAVED": 3}


def test_lost_response_after_write_reconciles_every_page_without_another_post(
    api: TestClient, spotify_playlist: SpotifyPlaylist, wait_for_migration
) -> None:
    seed(api, list(range(1, 102)))
    spotify_playlist.outcomes = ["after"]
    assert api.post(IMPORT, json=confirmation(api)).status_code == 200
    wait_for_migration(api, 1, "COMPLETED")
    assert [len(items) for _, items in spotify_playlist.posts] == [100, 1]
    assert spotify_playlist.read_offsets == [0, 0, 50, 0, 50, 100]
    assert journal(api)["counts"] == {"CONFIRMED_AFTER_ATTEMPT": 100, "SAVED": 1}
    assert [row["save_attempts"] for row in journal(api)["items"]] == [1] * 100


def test_failure_before_write_retries_only_after_verifying_the_unchanged_sequence(
    api: TestClient, spotify_playlist: SpotifyPlaylist, wait_for_migration
) -> None:
    seed(api, [1, 1, 2])
    spotify_playlist.outcomes = ["before"]
    assert api.post(IMPORT, json=confirmation(api)).status_code == 200
    assert (
        wait_for_migration(api, 1, "FAILED")["error"] == "spotify_write_outcome_unknown"
    )
    assert spotify_playlist.contents == []
    assert journal(api)["counts"] == {"IN_FLIGHT": 3}
    assert api.post(f"{MIGRATION}/retry").status_code == 202
    wait_for_migration(api, 1, "COMPLETED")
    expected = [track_uri(1), track_uri(1), track_uri(2)]
    assert spotify_playlist.posts == [(0, expected), (0, expected)]
    assert spotify_playlist.contents == expected
    assert [row["save_attempts"] for row in journal(api)["items"]] == [2] * 3


def test_restart_after_sent_batch_reconciles_before_sending_the_remaining_position(
    api: TestClient,
    spotify_playlist: SpotifyPlaylist,
    upstream: Mock,
    wait_for_migration,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed(api, list(range(1, 102)))
    worker = api.app.state.migration_worker
    with monkeypatch.context() as silent:
        silent.setattr(worker, "wake", lambda: None)
        assert api.post(IMPORT, json=confirmation(api)).status_code == 200
    with worker.write() as session:
        plan = ConfirmedImport.model_validate(
            session.get_one(Migration, 1).confirmed_import
        ).plan
        _initialize_targets(session, plan)
        for row in session.scalars(
            select(ImportItem).where(ImportItem.batch_index == 0)
        ):
            row.status = "IN_FLIGHT"
            row.save_attempts = 1
    spotify_playlist.contents = [track_uri(i) for i in range(1, 101)]
    spotify_playlist.version += 1
    worker.close()
    upstream.assert_not_called()

    with TestClient(create_app()) as restarted:
        assert restarted.get(MIGRATION).json()["status"] == "PAUSED"
        assert restarted.post(f"{MIGRATION}/resume").status_code == 202
        wait_for_migration(restarted, 1, "COMPLETED")
        assert spotify_playlist.posts == [(100, [track_uri(101)])]
        assert spotify_playlist.read_offsets == [0, 50, 0, 50, 100]
        assert journal(restarted)["counts"] == {
            "CONFIRMED_AFTER_ATTEMPT": 100,
            "SAVED": 1,
        }


def test_same_length_external_edit_stops_before_next_post(
    api: TestClient, spotify_playlist: SpotifyPlaylist, wait_for_migration
) -> None:
    seed(api, list(range(1, 102)))
    spotify_playlist.outcomes = ["edit"]
    assert api.post(IMPORT, json=confirmation(api)).status_code == 200
    assert (
        wait_for_migration(api, 1, "FAILED")["error"]
        == "spotify_playlist_content_conflict"
    )
    assert len(spotify_playlist.posts) == 1
    assert spotify_playlist.contents[:2] == [track_uri(2), track_uri(1)]
    assert spotify_playlist.read_offsets == [0, 0, 50]
    assert journal(api, 100)["items"][0]["error"] == "spotify_playlist_content_conflict"
    assert api.post(f"{MIGRATION}/retry").status_code == 202
    wait_for_migration(api, 1, "FAILED")
    assert len(spotify_playlist.posts) == 1


def test_prefilled_destination_is_not_used_even_if_its_items_match_the_plan(
    api: TestClient, spotify_playlist: SpotifyPlaylist, wait_for_migration
) -> None:
    seed(api, [1, 2])
    spotify_playlist.contents = [track_uri(1), track_uri(2)]
    assert api.post(IMPORT, json=confirmation(api)).status_code == 200
    assert (
        wait_for_migration(api, 1, "FAILED")["error"]
        == "spotify_playlist_content_conflict"
    )
    assert spotify_playlist.posts == []
    assert journal(api)["counts"] == {"PENDING": 2}


def test_final_verification_catches_a_positive_response_without_the_expected_contents(
    api: TestClient, spotify_playlist: SpotifyPlaylist, wait_for_migration
) -> None:
    seed(api, [1, 2])
    spotify_playlist.outcomes = ["missing"]
    assert api.post(IMPORT, json=confirmation(api)).status_code == 200
    state = wait_for_migration(api, 1, "FAILED")
    assert state["error"] == "spotify_playlist_content_conflict"
    assert state["collections"][0]["filled_at"] is None
    assert len(spotify_playlist.posts) == 1


def test_completed_creation_from_previous_version_can_queue_filling(
    api: TestClient,
    spotify_playlist: SpotifyPlaylist,
    upstream: Mock,
    wait_for_migration,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed(api, [1, 2])
    payload = confirmation(api)
    with monkeypatch.context() as old_behavior:
        old_behavior.setattr(
            "app.api.migrations.queue_playlist_filling", lambda *args: False
        )
        assert api.post(IMPORT, json=payload).json()["status"] == "READY"
    upstream.assert_not_called()
    assert api.post(IMPORT, json=payload).json()["status"] == "IMPORTING"
    wait_for_migration(api, 1, "COMPLETED")
    assert spotify_playlist.created == []
    assert spotify_playlist.posts == [(0, [track_uri(1), track_uri(2)])]


def test_incomplete_pagination_keeps_the_batch_unconfirmed_and_prevents_another_post(
    api: TestClient,
    spotify_playlist: SpotifyPlaylist,
    upstream: Mock,
    wait_for_migration,
) -> None:
    seed(api, list(range(1, 102)))
    spotify_playlist.outcomes = ["after"]

    def incomplete(request: httpx.Request) -> httpx.Response:
        reply = spotify_playlist.respond(request)
        if (
            request.method == "GET"
            and request.url.path.endswith("/items")
            and spotify_playlist.contents
        ):
            payload = reply.json()
            payload["next"] = None
            return httpx.Response(200, json=payload)
        return reply

    upstream.side_effect = incomplete
    assert api.post(IMPORT, json=confirmation(api)).status_code == 200
    assert wait_for_migration(api, 1, "FAILED")["error"] == "spotify_invalid_response"
    assert [len(items) for _, items in spotify_playlist.posts] == [100]
    assert journal(api)["counts"] == {"IN_FLIGHT": 100, "PENDING": 1}


def test_quota_on_reconciliation_resumes_without_second_post(
    api, upstream, spotify_playlist, wait_for_migration, monkeypatch
):
    seed(api, [1, 2])
    clock = Mock(return_value=1800000000.0)
    monkeypatch.setattr("app.services.migration_worker.time", clock)
    spotify_playlist.outcomes = ["after"]
    interrupted = False

    def respond(request):
        nonlocal interrupted
        if spotify_playlist.posts and not interrupted:
            assert request.method == "GET"
            interrupted = True
            return httpx.Response(
                429,
                headers={"Retry-After": "60"},
                json={"error": {"reason": "QUOTA_EXCEEDED"}},
            )
        return spotify_playlist.respond(request)

    upstream.side_effect = respond
    assert (
        api.post(MIGRATION + "/quota-auto-resume", json={"enabled": True}).status_code
        == 200
    )
    upstream.assert_not_called()
    assert api.post(IMPORT, json=confirmation(api)).status_code == 200
    wait_for_migration(api, 1, "WAITING_QUOTA")
    assert journal(api)["counts"] == {"IN_FLIGHT": 2}
    clock.return_value += 60
    api.app.state.migration_worker.wake()
    wait_for_migration(api, 1, "COMPLETED")
    assert journal(api)["counts"] == {"CONFIRMED_AFTER_ATTEMPT": 2}
    assert spotify_playlist.posts == [(0, [track_uri(1), track_uri(2)])]
