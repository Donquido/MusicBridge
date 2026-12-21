import csv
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
    ImportPortion,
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
        assert 0 <= position <= len(self.contents)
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
        requests = upstream.call_count
        report = restarted.get(f"{MIGRATION}/report?limit=1").json()
        assert report["counts"]["added"] == report["destination_positions"] == 101
        exported = restarted.get(f"{MIGRATION}/report/export?format=json").json()
        assert exported["counts"] == report["counts"]
        assert upstream.call_count == requests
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


def verify_match(match):
    match.candidates = [
        {
            "id": match.target_track_id,
            "uri": f"spotify:track:{match.target_track_id}",
            "is_playable": True,
        }
    ]


def staged_preview(api):
    response = api.get(PREVIEW, params={"staged": True})
    assert response.status_code == 200, response.text
    return response.json()


def test_staged_gate_and_unverified_tracks(api, upstream):
    seed(api, [1])
    assert api.get(PREVIEW + "?staged=true").status_code == 409
    assert (
        api.post(IMPORT, json={**confirmation(api), "staged": True}).status_code == 409
    )
    api.app.state.settings.staged_import_enabled = True
    draft = staged_preview(api)
    assert not draft["can_confirm"] and draft["remaining"]["review"] == 1
    assert (
        api.post(
            IMPORT, json={"staged": True, "preview_token": draft["preview_token"]}
        ).status_code
        == 409
    )
    upstream.assert_not_called()


def test_staged_quota_restart_append_and_replay(
    api, upstream, spotify_playlist, wait_for_migration, monkeypatch
):

    monkeypatch.setenv("STAGED_IMPORT_ENABLED", "true")
    api.app.state.settings.staged_import_enabled = True
    seed(api, [1, 1, 2, None], bound=False, liked_copy=True)
    worker = api.app.state.migration_worker
    deadline = time() + 3600
    with worker.write() as session:
        job = session.get_one(Migration, 1)
        job.status = "WAITING_QUOTA"
        job.options = {"quota_auto_resume": True, "copy_likes_to_playlist": True}
        job.resume_at = deadline
        job.current_track_id = 2
        job.error_message = "spotify_quota_exceeded"
        verify_match(session.get_one(Match, 1))
        second = session.get_one(Match, 2)
        second.status = "ERROR"
        second.error_message = "spotify_quota_exceeded"
    preview = staged_preview(api)
    assert preview["remaining"] == {"search": 1, "review": 0, "gaps": 1, "backfill": 0}
    assert preview["destination_items"] == 3
    payload = {"preview_token": preview["preview_token"], "staged": True}
    spotify_playlist.outcomes = ["after"]

    def interrupt(request):
        if spotify_playlist.posts:
            return httpx.Response(
                429,
                headers={"Retry-After": "60"},
                json={"error": {"reason": "QUOTA_EXCEEDED"}},
            )
        return spotify_playlist.respond(request)

    upstream.side_effect = interrupt
    assert api.post(IMPORT, json=payload).status_code == 200
    wait_for_migration(api, 1, "WAITING_QUOTA")
    with worker.write() as session:
        job = session.get_one(Migration, 1)
        assert job.phase == "IMPORTING" and not job.auto_resume_pending
        assert time() < job.resume_at < deadline
        assert (
            session.get_one(ImportPortion, (1, 1)).checkpoint["resume_at"] == deadline
        )
    assert api.post(IMPORT, json=payload).json()["revision"] == 1
    assert api.post(MIGRATION + "/resume").status_code == 409
    worker.close()
    upstream.side_effect = spotify_playlist.respond
    with TestClient(create_app()) as restarted:
        worker = restarted.app.state.migration_worker
        with worker.write() as session:
            session.get_one(Migration, 1).resume_at = time() - 1
        assert restarted.post(MIGRATION + "/resume").status_code == 202
        wait_for_migration(restarted, 1, "WAITING_QUOTA")
        with worker.write() as session:
            job = session.get_one(Migration, 1)
            assert (
                job.phase == "MATCHING"
                and job.resume_at == deadline
                and job.current_track_id == 2
            )
            assert job.auto_resume_pending and job.confirmed_import is None
            assert session.get_one(ImportPortion, (1, 1)).status == "COMPLETED"
        assert (
            restarted.patch(
                "/api/matches/1", json={"action": "skip", "version": 0}
            ).status_code
            == 409
        )
        assert restarted.get(MIGRATION + "/progress").json()["staged_revision"] == 1
        counts = restarted.get(MIGRATION + "/report").json()["counts"]
        assert restarted.get(MIGRATION + "/report/export").json()["counts"] == counts
        exported = next(
            csv.DictReader(
                restarted.get(MIGRATION + "/report/export?format=csv").text.splitlines()
            )
        )
        assert {k: int(exported[k]) for k in counts} == counts
        assert (
            counts["already_present"] == 1
            and counts["added"] == 2
            and counts["pending"] == 2
        )
        with worker.write() as session:
            second = session.get_one(Match, 2)
            second.status = "MATCHED"
            second.error_message = None
            verify_match(second)
            session.get_one(Migration, 1).resume_at = time() - 1
        assert restarted.post(MIGRATION + "/resume").status_code == 202
        wait_for_migration(restarted, 1, "AWAITING_REVIEW")
        assert restarted.post(IMPORT, json=payload).json()["status"] == "COMPLETED"
        assert restarted.get(PREVIEW).status_code == 409
        assert len(spotify_playlist.posts) == 1
        new = staged_preview(restarted)
        assert new["revision"] == 2 and new["destination_items"] == 2
        assert (
            restarted.post(
                IMPORT, json={"staged": True, "preview_token": new["preview_token"]}
            ).status_code
            == 200
        )
        wait_for_migration(restarted, 1, "COMPLETED")
        assert len(spotify_playlist.created) == 1
        assert spotify_playlist.posts == [(0, [track_uri(1)] * 2), (2, [track_uri(2)])]
        assert spotify_playlist.library_checks == [[track_uri(1)], [track_uri(2)]]
        assert restarted.get(MIGRATION + "/report").json()["counts"]["added"] == 3


def test_staged_gap_preview_and_cancel_keeps_import(
    api, spotify_playlist, wait_for_migration
):
    seed(api, [1, 2])
    api.app.state.settings.staged_import_enabled = True
    worker = api.app.state.migration_worker
    with worker.write() as session:
        verify_match(session.get_one(Match, 2))
    preview = staged_preview(api)
    payload = {"preview_token": preview["preview_token"], "staged": True}
    assert api.post(IMPORT, json=payload).status_code == 200
    wait_for_migration(api, 1, "AWAITING_REVIEW")
    with worker.write() as session:
        verify_match(session.get_one(Match, 1))
    draft = staged_preview(api)
    assert draft["remaining"]["backfill"] == 1 and draft["can_confirm"]
    assert api.post(MIGRATION + "/cancel").status_code == 200
    assert api.get(MIGRATION + "/report").json()["counts"]["added"] == 1
    assert spotify_playlist.contents == [track_uri(2)]


def test_staged_multiple_batches_and_explicit_finish(
    api, spotify_playlist, upstream, wait_for_migration
):
    seed(api, list(range(1, 103)), liked_copy=True, bound=False)
    api.app.state.settings.staged_import_enabled = True
    with api.app.state.migration_worker.write() as session:
        session.get_one(Migration, 1).options = {"copy_likes_to_playlist": True}
        for match in session.scalars(select(Match).where(Match.id <= 101)):
            verify_match(match)
    draft = staged_preview(api)
    assert draft["destination_items"] == 202
    saved = []

    def respond(request):
        if request.url.path == "/v1/me/library/contains":
            return httpx.Response(
                200, json=[False] * len(request.url.params["uris"].split(","))
            )
        if request.method == "PUT":
            saved.append(request.url.params["uris"].split(","))
            return httpx.Response(200)
        return spotify_playlist.respond(request)

    upstream.side_effect = respond
    assert (
        api.post(
            IMPORT, json={"staged": True, "preview_token": draft["preview_token"]}
        ).status_code
        == 200
    )
    wait_for_migration(api, 1, "AWAITING_REVIEW")
    assert [len(batch) for batch in saved] == [40, 40, 21]
    assert [len(batch) for _, batch in spotify_playlist.posts] == [100, 1]
    assert (
        api.patch("/api/matches/102", json={"action": "skip", "version": 0}).status_code
        == 200
    )
    draft = staged_preview(api)
    assert draft["destination_items"] == 0 and draft["can_confirm"]
    upstream.reset_mock()
    assert (
        api.post(
            IMPORT, json={"staged": True, "preview_token": draft["preview_token"]}
        ).status_code
        == 200
    )
    wait_for_migration(api, 1, "COMPLETED")
    upstream.assert_not_called()


def portion(api, numbers, status, wait_for_migration):
    with api.app.state.migration_worker.write() as session:
        for match in session.scalars(select(Match)):
            if int(match.target_track_id) in numbers:
                verify_match(match)
    draft = staged_preview(api)
    assert draft["can_confirm"]
    response = api.post(
        IMPORT, json={"preview_token": draft["preview_token"], "staged": True}
    )
    assert response.status_code == 200, response.text
    return wait_for_migration(api, 1, status)


@pytest.mark.parametrize(
    "source,initial,late,positions",
    [
        ([1, 2, 3, 4, 5], [1, 3, 5], [[4], [2]], [2, 1]),
        ([1, 2, 1, 3], [1, 3], [[2]], [1]),
        ([1, 2, 3, 4], [2, 3], [[1, 4]], [0, 3]),
        ([1] + [2] * 101 + [3], [1, 3], [[2]], [1, 101]),
    ],
)
def test_insert_by_occurrence(
    api, spotify_playlist, wait_for_migration, source, initial, late, positions
):
    seed(api, source, bound=False)
    api.app.state.settings.staged_import_enabled = True
    portion(api, initial, "AWAITING_REVIEW", wait_for_migration)
    spotify_playlist.outcomes = ["after"]
    ready = set(initial)
    for group in late:
        ready.update(group)
        portion(
            api,
            group,
            "COMPLETED" if ready == set(source) else "AWAITING_REVIEW",
            wait_for_migration,
        )
        assert spotify_playlist.contents == [track_uri(i) for i in source if i in ready]
    assert [pos for pos, _ in spotify_playlist.posts[1:]] == positions
    assert len(spotify_playlist.created) == 1
    items = [
        item
        for offset in range(0, len(source), 100)
        for item in journal(api, offset)["items"]
    ]
    assert [(r["source_position"], r["target_position"], r["uri"]) for r in items] == [
        (i, i, track_uri(n)) for i, n in enumerate(source)
    ]
    if len(source) == 103:
        assert items[100]["batch_index"] + 1 == items[101]["batch_index"]
    assert items[source.index(late[0][0])]["status"] == "CONFIRMED_AFTER_ATTEMPT"


@pytest.mark.parametrize("edit", ["extra", "swap", "version", "race"])
def test_backfill_conflict(api, spotify_playlist, wait_for_migration, edit):
    seed(api, [1, 2, 3])
    api.app.state.settings.staged_import_enabled = True
    portion(api, [1, 3], "AWAITING_REVIEW", wait_for_migration)
    if edit == "race":
        spotify_playlist.outcomes = ["edit"]
    else:
        spotify_playlist.version += 1
        if edit == "extra":
            spotify_playlist.contents.insert(1, track_uri(9))
        if edit == "swap":
            spotify_playlist.contents.reverse()
    failed = portion(api, [2], "FAILED", wait_for_migration)
    assert failed["error"] == "spotify_playlist_content_conflict"
    diff = api.get(MIGRATION + "/progress").json()["playlist_conflict"]
    assert diff["position"] == {"extra": 2, "version": None, "swap": 1, "race": 1}[edit]
    assert diff["actual_count"] == len(spotify_playlist.contents)
    assert len(spotify_playlist.posts) == (2 if edit == "race" else 1)
    assert [r["target_position"] for r in journal(api)["items"]] == [0, 1, None]


@pytest.mark.parametrize("accepted", [True, False])
def test_insertion_restart(
    api, spotify_playlist, wait_for_migration, monkeypatch, accepted
):
    monkeypatch.setenv("STAGED_IMPORT_ENABLED", "true")
    api.app.state.settings.staged_import_enabled = True
    seed(api, [1, 2, 3])
    portion(api, [1, 3], "AWAITING_REVIEW", wait_for_migration)
    if accepted:

        def crash(*args, **kwargs):
            raise OSError("SQLite commit interrupted")

        with monkeypatch.context() as patch:
            patch.setattr("app.services.playlist_filling._commit_insertion", crash)
            portion(api, [2], "FAILED", wait_for_migration)
    else:
        spotify_playlist.outcomes = ["before"]
        portion(api, [2], "FAILED", wait_for_migration)
    assert journal(api)["counts"] == {"SAVED": 2, "IN_FLIGHT": 1}
    api.app.state.migration_worker.close()
    with TestClient(create_app()) as restarted:
        assert restarted.post(MIGRATION + "/retry").status_code == 202
        wait_for_migration(restarted, 1, "COMPLETED")
        assert spotify_playlist.contents == [track_uri(i) for i in [1, 2, 3]]
        assert len(spotify_playlist.posts) == (2 if accepted else 3)


def test_backfill_version_change_requires_explicit_retry(
    api, spotify_playlist, wait_for_migration
):
    seed(api, [1, 2, 3])
    api.app.state.settings.staged_import_enabled = True
    portion(api, [1, 3], "AWAITING_REVIEW", wait_for_migration)
    spotify_playlist.version += 1
    portion(api, [2], "FAILED", wait_for_migration)
    assert len(spotify_playlist.posts) == 1
    assert api.post(MIGRATION + "/retry").status_code == 202
    wait_for_migration(api, 1, "COMPLETED")
    assert spotify_playlist.contents == [track_uri(i) for i in [1, 2, 3]]


ORDER = MIGRATION + "/playlists/1/order"


def get_order(api):
    response = api.get(MIGRATION + "/tracks?playlist_id=1&order_view=compare")
    assert response.status_code == 200, response.text
    return response.json()


def test_manual_draft_version_undo_and_likes(api, upstream):
    seed(api, [1, 2, 1, 3], liked_copy=True, bound=False)
    payload = {"action": "move", "version": 0, "source": 2, "to": 0}
    assert api.post(ORDER, json=payload).status_code == 400
    assert "draft" not in get_order(api)
    payload["copy_likes_to_playlist"] = True
    assert api.post(ORDER, json=payload).is_success
    assert api.post(ORDER, json=payload).status_code == 409

    def order():
        page = api.get(
            MIGRATION
            + "/tracks?playlist_id=1&order_view=compare&copy_likes_to_playlist=true"
        ).json()
        return [r["position"] for r in page["items"]]

    assert order() == [2, 0, 1, 3]
    assert [r["position"] for r in get_order(api)["items"]] == [0, 1, 2, 3]
    for version, action in [(1, "undo"), (2, "move"), (3, "discard")]:
        assert api.post(
            ORDER, json={**payload, "action": action, "version": version}
        ).is_success
        assert order() == ([2, 0, 1, 3] if action == "move" else [0, 1, 2, 3])
    upstream.assert_not_called()


def mock_reorder(upstream, model, mode="success"):
    puts = []

    def respond(request):
        if request.url.path == "/v1/me":
            return httpx.Response(
                200, json={"account_id": "target-account", "id": "owner"}
            )
        if request.url.params.get("fields") == "id,owner(id),public":
            return httpx.Response(
                200, json={"id": TARGET, "owner": {"id": "owner"}, "public": False}
            )
        if request.method != "PUT":
            return model.respond(request)
        assert request.url.path == f"/v1/playlists/{TARGET}/items"
        body = json.loads(request.content)
        assert set(body) == {
            "range_start",
            "range_length",
            "insert_before",
            "snapshot_id",
        }
        assert body["snapshot_id"] == model.snapshot
        puts.append(body)
        if mode == "denied":
            return httpx.Response(403)
        i, n, j = body["range_start"], body["range_length"], body["insert_before"]
        block = model.contents[i : i + n]
        del model.contents[i : i + n]
        model.contents[j:j] = block
        model.version += 1
        if mode == "lost":
            raise httpx.ReadTimeout("Lost response")
        return httpx.Response(200, json={"snapshot_id": model.snapshot})

    upstream.side_effect = respond
    return puts


def apply_order(api):
    draft = get_order(api)["draft"]
    return api.post(
        ORDER,
        json={
            "action": "apply",
            **{k: draft[k] for k in ("snapshot", "version", "target_id")},
        },
    )


def test_second_repeat_gap_and_restore(
    api, upstream, spotify_playlist, wait_for_migration
):
    seed(api, [1, 2, 1, 3], bound=False)
    api.app.state.settings.staged_import_enabled = True
    stale = confirmation(api)
    assert api.post(
        ORDER, json={"action": "move", "version": 0, "source": 2, "to": 3}
    ).is_success
    assert api.post(IMPORT, json=stale).status_code == 409
    assert [r["position"] for r in get_order(api)["items"]] == [0, 1, 3, 2]
    portion(api, [1, 3], "AWAITING_REVIEW", wait_for_migration)
    assert spotify_playlist.contents == [track_uri(i) for i in [1, 3, 1]]
    portion(api, [2], "COMPLETED", wait_for_migration)
    assert spotify_playlist.contents == [track_uri(i) for i in [1, 2, 3, 1]]
    assert api.post(ORDER, json={"action": "reset", "version": 1}).is_success
    assert get_order(api)["draft"]["differences"] == 2
    assert [r["source_position"] for r in journal(api)["items"]] == [0, 1, 3, 2]
    puts = mock_reorder(upstream, spotify_playlist, "lost")
    result = apply_order(api)
    assert result.is_success, result.text
    assert (
        len(puts) == 1 and puts[0]["range_start"] == 3 and puts[0]["insert_before"] == 2
    )
    assert spotify_playlist.contents == [track_uri(i) for i in [1, 2, 1, 3]]
    assert [r["source_position"] for r in journal(api)["items"]] == [0, 1, 2, 3]
    assert get_order(api)["draft"]["differences"] == 0


@pytest.mark.parametrize("mode", ["version", "denied"])
def test_no_replace_on_conflict_or_denied(
    api, upstream, spotify_playlist, wait_for_migration, mode
):
    seed(api, [1, 2, 3], bound=False)
    assert api.post(IMPORT, json=confirmation(api)).is_success
    wait_for_migration(api, 1, "COMPLETED")
    assert api.post(
        ORDER, json={"action": "move", "version": 0, "source": 2, "to": 0}
    ).is_success
    puts = mock_reorder(upstream, spotify_playlist, mode)
    if mode == "version":
        spotify_playlist.version += 1
    assert apply_order(api).status_code == 409
    assert len(puts) == (0 if mode == "version" else 1)
    assert spotify_playlist.contents == [track_uri(i) for i in [1, 2, 3]]
    assert get_order(api)["draft"]["differences"] == 3


def test_moved_gap_follows_draft_across_portions(
    api, spotify_playlist, wait_for_migration, upstream
):
    api.app.state.settings.staged_import_enabled = True
    seed(api, [1, 2, 3, 4], bound=False)
    portion(api, [1, 3, 4], "AWAITING_REVIEW", wait_for_migration)
    assert api.post(
        ORDER, json={"action": "move", "version": 0, "source": 1, "to": 0}
    ).is_success
    assert get_order(api)["draft"]["differences"] == 0
    assert api.post(
        ORDER, json={"action": "move", "version": 1, "source": 3, "to": 0}
    ).is_success
    assert api.get(PREVIEW + "?staged=true").status_code == 409
    puts = mock_reorder(upstream, spotify_playlist)
    assert apply_order(api).is_success
    assert len(puts) == 1
    portion(api, [2], "COMPLETED", wait_for_migration)
    assert spotify_playlist.contents == [track_uri(i) for i in [4, 2, 1, 3]]
    assert [r["source_position"] for r in journal(api)["items"]] == [3, 1, 0, 2]


def test_full_manual_order_changes_only_private_copy(
    api, spotify_playlist, wait_for_migration
):
    seed(api, [1, 2, 1, 3], liked_copy=True, bound=False)
    assert api.post(
        ORDER,
        json={
            "action": "move",
            "version": 0,
            "source": 2,
            "to": 3,
            "copy_likes_to_playlist": True,
        },
    ).is_success
    assert api.post(IMPORT, json=confirmation(api, copy=True)).is_success
    wait_for_migration(api, 1, "COMPLETED")
    assert spotify_playlist.contents == [track_uri(i) for i in [1, 2, 3, 1]]
    assert spotify_playlist.library_checks == [[track_uri(i) for i in [1, 2, 3]]]
    assert get_order(api)["ordered"]


def fresh_likes(api, monkeypatch, wait_for_migration, tracks, **options):
    from yandex_music import Track as YandexTrack

    from app.providers import yandex

    monkeypatch.setattr(
        yandex,
        "read_source_collection",
        lambda token, user, collection: yandex.SourceCollection(
            collection,
            [yandex.SourceEntry(str(n), None, None, True, None) for n in tracks],
        ),
    )
    monkeypatch.setattr(
        yandex,
        "read_source_tracks",
        lambda token, ids: {
            i: YandexTrack(id=i, title=f"Track {i}", available=True) for i in ids
        },
    )
    result = api.post(
        "/api/migrations",
        json={
            "source_connection_id": 1,
            "target_connection_id": 2,
            "include_likes": True,
            **options,
        },
    )
    assert result.status_code == 201, result.text
    mid = result.json()["id"]
    url = f"/api/migrations/{mid}"
    assert api.post(url + "/start").status_code == 202
    wait_for_migration(api, mid, "AWAITING_REVIEW")
    return url


def import_fresh(api, url, wait_for_migration, status="COMPLETED"):
    draft = api.get(url + "/preview")
    assert draft.status_code == 200 and draft.json()["can_confirm"], draft.text
    result = api.post(
        url + "/import", json={"preview_token": draft.json()["preview_token"]}
    )
    assert result.is_success, result.text
    wait_for_migration(api, int(url.split("/")[-1]), status)


def test_incremental_likes_no_restore_without_opt_in(
    api, monkeypatch, upstream, spotify_playlist, wait_for_migration
):
    seed(api, [1, 2], liked_copy=True, bound=False)
    assert api.post(IMPORT, json=confirmation(api)).is_success
    wait_for_migration(api, 1, "COMPLETED")
    writes = []

    def respond(request):
        uris = request.url.params["uris"].split(",")
        if request.method == "GET":
            return httpx.Response(200, json=[u != track_uri(1) for u in uris])
        assert request.method == "PUT"
        writes.extend(uris)
        return httpx.Response(200)

    upstream.side_effect = respond
    for restore in [False, False, True]:
        url = fresh_likes(
            api, monkeypatch, wait_for_migration, [1, 2], restore_removed_likes=restore
        )
        summary = api.get(url + "/preview").json()["like_summary"]
        assert summary["transferred"] == 2 and summary["new"] == 0
        import_fresh(api, url, wait_for_migration)
        assert writes == ([track_uri(1)] if restore else [])
        assert api.get(url + "/report").json()["counts"]["skipped"] == int(not restore)


def test_incremental_likes_hundred_new_and_previous_gap(
    api, monkeypatch, upstream, spotify_playlist, wait_for_migration
):
    seed(api, [1, None, 3], liked_copy=True, bound=False)
    assert api.post(IMPORT, json=confirmation(api)).is_success
    wait_for_migration(api, 1, "COMPLETED")

    def matching(engine, reader, mid, **kwargs):
        with api.app.state.migration_worker.write() as session:
            assert [
                m.track_id
                for m in session.scalars(select(Match).where(Match.migration_id == mid))
            ] == [1, 2]
            for i in range(4, 104):
                session.add(
                    Match(
                        migration_id=mid,
                        track_id=i,
                        status="MATCHED",
                        target_track_id=f"{i:022d}",
                    )
                )
        return True

    monkeypatch.setattr("app.services.migration_worker.run_matching", matching)
    url = fresh_likes(api, monkeypatch, wait_for_migration, [1, 2, *range(4, 104)])
    for group, total in [("new", 100), ("unresolved", 1), ("transferred", 1)]:
        response = api.get(
            url + "/tracks", params={"status": "all", "like_group": group}
        ).json()
        assert response["total"] == response["like_summary"][group] == total
    saved = set()

    def respond(request):
        uris = request.url.params["uris"].split(",")
        if request.method == "GET":
            return httpx.Response(
                200, json=[u in saved or u == track_uri(1) for u in uris]
            )
        assert (
            request.method == "PUT" and len(uris) <= 40 and not saved.intersection(uris)
        )
        saved.update(uris)
        if len(saved) < 40:
            raise httpx.ReadTimeout("Lost acknowledgement")
        return httpx.Response(200)

    upstream.side_effect = respond
    import_fresh(api, url, wait_for_migration)
    assert saved == {track_uri(i) for i in range(4, 104)}


@pytest.mark.parametrize("conflict", [True, False])
def test_incremental_private_copy(
    api, monkeypatch, upstream, spotify_playlist, wait_for_migration, conflict
):
    seed(api, [1, 2], liked_copy=True, bound=False)
    assert api.post(IMPORT, json=confirmation(api, copy=True)).is_success
    wait_for_migration(api, 1, "COMPLETED")
    copies = api.get("/api/migrations/like-copies?source=1&target=2").json()
    assert copies[0]["id"] == 1
    mock_reorder(upstream, spotify_playlist)

    def matching(engine, reader, mid, **kwargs):
        with api.app.state.migration_worker.write() as session:
            session.add(
                Match(
                    migration_id=mid,
                    track_id=3,
                    status="MATCHED",
                    target_track_id=f"{3:022d}",
                )
            )
        return True

    monkeypatch.setattr("app.services.migration_worker.run_matching", matching)
    url = fresh_likes(
        api,
        monkeypatch,
        wait_for_migration,
        [1, 3, 2],
        copy_likes_to_playlist=True,
        reuse_likes_playlist_id=1,
    )
    if conflict:
        spotify_playlist.contents.reverse()
        spotify_playlist.version += 1
    import_fresh(api, url, wait_for_migration, "FAILED" if conflict else "COMPLETED")
    assert len(spotify_playlist.created) == 1
    if conflict:
        assert len(spotify_playlist.posts) == 1
        assert api.get(url + "/progress").json()["playlist_conflict"]["position"] == 1
    else:
        assert spotify_playlist.contents == [track_uri(i) for i in [1, 3, 2]]
        assert spotify_playlist.posts[-1] == (1, [track_uri(3)])


def test_incremental_history_ignores_failed_and_other_accounts(
    api, monkeypatch, spotify_playlist, wait_for_migration
):
    seed(api, [1, 2], liked_copy=True, bound=False)
    assert api.post(IMPORT, json=confirmation(api, copy=True)).is_success
    wait_for_migration(api, 1, "COMPLETED")
    with api.app.state.migration_worker.write() as session:
        create_connection(
            session, provider="yandex", external_user_id="other", credentials=b"mock"
        )
        session.flush()
        session.add(
            Migration(
                id=2, source_connection_id=1, target_connection_id=2, status="FAILED"
            )
        )
        session.flush()
        session.add(
            Playlist(
                migration_id=2,
                source_playlist_id="liked_tracks",
                name="Failed",
                status="FETCHED",
            )
        )
    assert api.get("/api/migrations/like-copies?source=3&target=2").json() == []
    assert (
        api.post(
            "/api/migrations",
            json={
                "source_connection_id": 3,
                "target_connection_id": 2,
                "include_likes": True,
                "copy_likes_to_playlist": True,
                "reuse_likes_playlist_id": 1,
            },
        ).status_code
        == 409
    )
    url = fresh_likes(api, monkeypatch, wait_for_migration, [2])
    assert api.get(url + "/preview").json()["like_summary"]["previous_id"] == 1
    import_fresh(api, url, wait_for_migration)
    assert spotify_playlist.contents == [track_uri(1), track_uri(2)]


@pytest.mark.parametrize("staged", [True, False])
def test_incremental_copy_unchanged(
    api, monkeypatch, upstream, spotify_playlist, wait_for_migration, staged
):
    seed(api, [1, 2], liked_copy=True, bound=False)
    with api.app.state.migration_worker.write() as session:
        for record in session.scalars(select(Match)):
            verify_match(record)
    assert api.post(IMPORT, json=confirmation(api, copy=True)).is_success
    wait_for_migration(api, 1, "COMPLETED")
    mock_reorder(upstream, spotify_playlist)
    url = fresh_likes(
        api,
        monkeypatch,
        wait_for_migration,
        [1, 2],
        copy_likes_to_playlist=True,
        reuse_likes_playlist_id=1,
    )
    api.app.state.settings.staged_import_enabled = True
    draft = api.get(url + "/preview", params={"staged": staged}).json()
    assert draft["collections"][0]["destinations"][1]["item_count"] == 0
    assert api.post(
        url + "/import",
        json={"staged": staged, "preview_token": draft["preview_token"]},
    ).is_success
    wait_for_migration(api, 2, "COMPLETED")
    assert len(spotify_playlist.created) == len(spotify_playlist.posts) == 1
    assert api.get(url + "/report").json()["counts"]["already_present"] == 4
