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
from sqlalchemy.orm import Session

from app.database.engine import create_database_engine
from app.database.models import Match, Migration, Playlist, PlaylistItem, Track
from app.database.queries import create_connection
from app.main import create_app
from app.providers.spotify import Tokens

ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"
LINKED_TRACK = "A" * 22
ALTERNATIVE = "B" * 22


def spotify_track(track_id: str = LINKED_TRACK, **overrides) -> dict:
    return {
        "id": track_id,
        "type": "track",
        "name": "Песня (Live)",
        "artists": [{"name": "Ёлка"}],
        "duration_ms": 180_000,
        "album": {
            "name": "Концерт",
            "images": [{"url": "https://i.scdn.co/image/test"}],
        },
        "is_playable": True,
        **overrides,
    }


def page(*tracks: dict) -> httpx.Response:
    return httpx.Response(200, json={"tracks": {"items": list(tracks), "next": None}})


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> Mock:
    handler = Mock(side_effect=AssertionError("Unexpected Spotify request"))

    def send(_client, request, **_kwargs):
        assert request.method == "GET"
        assert request.url.host == "api.spotify.com"
        return httpx.MockTransport(handler).handle_request(request)

    monkeypatch.setattr(httpx.Client, "send", send)
    return handler


@pytest.fixture
def api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, upstream: Mock
) -> Iterator[TestClient]:
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'review.db'}")
    monkeypatch.setenv("APP_PORT", "8080")
    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "mock-client")
    monkeypatch.setenv("SPOTIFY_REDIRECT_URI", "")
    monkeypatch.setenv("ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("MATCH_MAX_SEARCH_ATTEMPTS", "2")
    command.upgrade(Config(str(ALEMBIC_INI)), "head")
    engine = create_database_engine()
    try:
        with Session(engine) as session, session.begin():
            create_connection(
                session,
                provider="yandex",
                external_user_id="yandex",
                credentials=b"mock-yandex",
            )
            session.flush()
            tokens = Tokens(
                access_token="access", refresh_token="refresh", expires_at=time() + 3600
            )
            create_connection(
                session,
                provider="spotify",
                external_user_id="spotify",
                credentials=tokens.model_dump_json().encode(),
            )
            session.add_all(
                Migration(
                    id=i,
                    source_connection_id=1,
                    target_connection_id=2,
                    status="AWAITING_REVIEW",
                )
                for i in (1, 2)
            )
            session.flush()
            session.add_all(
                Playlist(
                    id=i,
                    migration_id=1,
                    source_playlist_id=str(i),
                    name=f"List {i}",
                    status="FETCHED",
                )
                for i in (1, 2)
            )
            session.add_all(
                Track(
                    id=i,
                    provider="yandex",
                    source_id=str(i),
                    title=title,
                    artists=[artist],
                    duration_ms=180_000,
                    source_metadata={
                        "source_url": f"https://music.yandex.ru/track/{i}"
                    },
                )
                for i, (title, artist) in enumerate(
                    [
                        ("Песня (Live)", "Ёлка"),
                        ("Зима 100%", "Другой"),
                        ("Песня без пары", "Группа"),
                        ("Совпало", "Same"),
                    ],
                    start=1,
                )
            )
            session.flush()
            session.add_all(
                PlaylistItem(
                    playlist_id=playlist_id, position=position, track_id=track_id
                )
                for playlist_id, tracks in ((1, [1, 2, 1, None]), (2, [1, 3, 4]))
                for position, track_id in enumerate(tracks)
            )
            session.add_all(
                [
                    Match(
                        id=1,
                        migration_id=1,
                        track_id=1,
                        status="REVIEW_REQUIRED",
                        confidence=85.0,
                        candidates=[
                            {
                                "id": ALTERNATIVE,
                                "score": 85.0,
                                "criteria": [{"name": "title"}],
                                "url": f"https://open.spotify.com/track/{ALTERNATIVE}",
                            },
                            {"id": "unavailable", "score": 98.0, "is_playable": False},
                        ],
                    ),
                    Match(
                        id=2,
                        migration_id=1,
                        track_id=2,
                        status="REVIEW_REQUIRED",
                        confidence=70,
                    ),
                    Match(id=3, migration_id=1, track_id=3, status="NOT_FOUND"),
                    Match(
                        id=4,
                        migration_id=1,
                        track_id=4,
                        status="MATCHED",
                        confidence=100,
                    ),
                    Match(id=5, migration_id=2, track_id=1, status="REVIEW_REQUIRED"),
                ]
            )
    finally:
        engine.dispose()

    with TestClient(create_app()) as client:
        yield client


def listed_ids(payload: dict) -> list[int]:
    return [item["match"]["id"] for item in payload["items"]]


def test_review_list_filters_searches_and_sorts_in_database(api: TestClient) -> None:
    url = "/api/migrations/1/tracks"
    default = api.get(url).json()
    assert default["total"] == 3
    assert listed_ids(default) == [1, 2, 3]
    assert listed_ids(api.get(url, params={"q": "ёЛКА"}).json()) == [1]
    assert listed_ids(api.get(url, params={"q": "ПЕСНЯ"}).json()) == [1, 3]
    assert listed_ids(api.get(url, params={"q": "%"}).json()) == [2]
    assert listed_ids(api.get(url, params={"status": "NOT_FOUND"}).json()) == [3]
    page = api.get(
        url, params={"status": "all", "sort": "score_desc", "offset": 1, "limit": 2}
    ).json()
    assert (page["total"], page["offset"], page["limit"]) == (4, 1, 2)
    assert listed_ids(page) == [1, 2]
    assert listed_ids(api.get(url, params={"sort": "score_asc"}).json()) == [2, 1, 3]
    assert api.get("/api/migrations/999/tracks").status_code == 404

    positions = api.get(url, params={"playlist_id": 1}).json()
    assert positions["total"] == 4
    assert [row["position"] for row in positions["items"]] == [0, 1, 2, 3]
    assert positions["items"][3]["track"] is None
    filtered = api.get(url, params={"playlist_id": 1, "q": "ёлка"}).json()
    assert filtered["total"] == 2
    assert listed_ids(filtered) == [1, 1]


def test_review_detail_can_select_change_skip_and_reset_without_network(
    api: TestClient, upstream: Mock
) -> None:
    url = "/api/matches/1"
    detail = api.get(url).json()
    assert detail["migration_id"] == 1
    assert detail["track"]["source_url"].endswith("/1")
    assert detail["candidates"][0]["criteria"] == [{"name": "title"}]
    assert api.get("/api/matches/999").status_code == 404

    selection = {"action": "select", "candidate_id": ALTERNATIVE}
    result = api.patch(url, json=selection).json()
    assert (result["status"], result["target_track_id"], result["confidence"]) == (
        "MATCHED",
        ALTERNATIVE,
        85.0,
    )
    assert result["manually_selected"] is True
    assert (
        api.patch(url, json={**selection, "candidate_id": "unavailable"}).status_code
        == 409
    )
    assert (
        api.patch(url, json={**selection, "candidate_id": "unknown"}).status_code == 404
    )
    assert api.get(url).json() == result

    skipped = api.patch(url, json={"action": "skip"}).json()
    assert (
        skipped["status"],
        skipped["target_track_id"],
        skipped["manually_selected"],
    ) == ("SKIPPED", None, True)
    reopened = api.patch(url, json={"action": "reset"}).json()
    assert reopened["status"] == "REVIEW_REQUIRED"
    assert reopened["manually_selected"] is False
    stats = api.get("/api/migrations/1/progress").json()["spotify_usage"]
    assert stats["cache_hits"] == 1 and stats["total"] == 0
    assert reopened["candidates"] == detail["candidates"]
    assert api.patch(url, json=selection).json()["target_track_id"] == ALTERNATIVE
    upstream.assert_not_called()


@pytest.mark.parametrize(
    "reference",
    [
        f"https://open.spotify.com/intl-de/track/{LINKED_TRACK}?si=xyz",
        f"spotify:track:{LINKED_TRACK}",
    ],
)
def test_track_reference_reads_catalog_and_preserves_choice_across_restart_and_new_search(
    api: TestClient, upstream: Mock, reference: str
) -> None:
    url = "/api/matches/1"
    upstream.side_effect = [httpx.Response(200, json=spotify_track())]
    response = api.patch(url, json={"action": "select", "spotify_track": reference})
    assert response.status_code == 200
    before_restart = response.json()
    assert before_restart["target_track_id"] == LINKED_TRACK
    first = before_restart["candidates"][0]
    assert (first["album"], first["versions"], first["cover_url"]) == (
        "Концерт",
        ["live"],
        "https://i.scdn.co/image/test",
    )
    assert upstream.call_args.args[0].url.path == f"/v1/tracks/{LINKED_TRACK}"

    upstream.side_effect = [page(*(spotify_track(str(i) * 22) for i in range(6)))]
    with TestClient(create_app()) as restarted:
        assert restarted.get(url).json() == before_restart
        response = restarted.post(
            f"{url}/search", json={"query": 'track:"Песня" artist:"Ёлка"'}
        )
        assert response.status_code == 200
        after = response.json()
    assert after["status"] == "MATCHED"
    assert (
        after["target_track_id"] == LINKED_TRACK and after["manually_selected"] is True
    )
    assert len(after["candidates"]) == 5
    assert after["candidates"][0] == first
    request = upstream.call_args.args[0]
    assert request.url.path == "/v1/search"
    assert dict(request.url.params) == {
        "type": "track",
        "q": 'track:"Песня" artist:"Ёлка"',
        "limit": "10",
        "offset": "0",
    }


@pytest.mark.parametrize(
    "reference",
    [
        f"spotify:album:{LINKED_TRACK}",
        f"https://open.spotify.com/playlist/{LINKED_TRACK}",
        f"https://another.example/track/{LINKED_TRACK}",
        f"https://open.spotify.com@another.example/track/{LINKED_TRACK}",
        f"https://open.spotify.com/track/{LINKED_TRACK}/extra",
    ],
)
def test_invalid_reference_is_rejected_before_provider_request(
    api: TestClient, upstream: Mock, reference: str
) -> None:
    reply = api.patch(
        "/api/matches/1", json={"action": "select", "spotify_track": reference}
    )
    assert reply.status_code == 400
    assert reply.json() == {"error": {"code": "spotify_track_reference_required"}}
    upstream.assert_not_called()


def test_reference_unavailable_and_search_error_keep_previous_decision(
    api: TestClient, upstream: Mock
) -> None:
    url = "/api/matches/1"
    before = api.patch(url, json={"action": "skip"}).json()
    upstream.side_effect = [
        httpx.Response(200, json=spotify_track(restrictions={"reason": "market"})),
        httpx.Response(
            429,
            headers={"Retry-After": "120"},
            json={"error": {"reason": "QUOTA_EXCEEDED"}},
        ),
    ]
    reply = api.patch(
        url, json={"action": "select", "spotify_track": f"spotify:track:{LINKED_TRACK}"}
    )
    assert reply.status_code == 409
    assert api.get(url).json() == before

    reply = api.post(f"{url}/search")
    assert reply.status_code == 429
    assert reply.headers["retry-after"] == "120"
    assert api.get(url).json() == before


def test_bulk_skip_is_atomic_and_repeated_search_keeps_manual_skips(
    api: TestClient, upstream: Mock
) -> None:
    url = "/api/migrations/1/matches"
    reply = api.post(f"{url}/skip", json={"match_ids": [1, 5]})
    assert reply.status_code == 404
    assert api.get("/api/matches/1").json()["status"] == "REVIEW_REQUIRED"

    reply = api.post(f"{url}/skip", json={"match_ids": [1, 3, 1]})
    assert reply.json() == {"updated_match_ids": [1, 3]}
    upstream.assert_not_called()
    upstream.side_effect = [
        page(spotify_track()),
        page(spotify_track()),
        page(spotify_track()),
    ]
    assert api.post(f"{url}/search", json={"match_ids": [1, 3]}).json() == {
        "updated_match_ids": [1, 3]
    }
    for id_ in (1, 3):
        match = api.get(f"/api/matches/{id_}").json()
        assert (
            match["status"],
            match["target_track_id"],
            match["manually_selected"],
        ) == ("SKIPPED", None, True)
        assert match["candidates"]
    assert api.get("/api/matches/5").json()["status"] == "REVIEW_REQUIRED"


def test_bulk_search_reports_partial_progress_and_stops_at_quota(
    api: TestClient, upstream: Mock
) -> None:
    upstream.side_effect = [
        page(spotify_track()),
        page(),
        httpx.Response(429, json={"error": {"reason": "QUOTA_EXCEEDED"}}),
    ]
    reply = api.post("/api/migrations/1/matches/search", json={"match_ids": [1, 2, 3]})
    assert reply.status_code == 429
    assert reply.json() == {
        "updated_match_ids": [1],
        "failed_match_id": 2,
        "error": {"code": "spotify_quota_exceeded"},
    }
    assert api.get("/api/matches/1").json()["candidates"][0]["id"] == LINKED_TRACK
    assert api.get("/api/matches/3").json()["search_attempts"] == 0
    stats = api.get("/api/migrations/1/progress").json()["spotify_usage"]
    assert stats["total"] == upstream.call_count
    assert stats["operations"]["manual"] == 3 and stats["quota_exceeded"] == 1
    assert upstream.call_count == 3


def test_mutations_require_review_state(api: TestClient, upstream: Mock) -> None:
    with api.app.state.migration_worker.write() as session:
        session.get_one(Migration, 1).status = "IMPORTING"
    assert api.patch("/api/matches/1", json={"action": "skip"}).status_code == 409
    assert api.post("/api/matches/1/search").status_code == 409
    assert (
        api.post("/api/migrations/1/matches/skip", json={"match_ids": [1]}).status_code
        == 409
    )
    assert api.get("/api/matches/1").json()["status"] == "REVIEW_REQUIRED"
    upstream.assert_not_called()


def test_search_cannot_override_a_concurrent_manual_decision(
    api: TestClient, upstream: Mock
) -> None:
    reading, release = Event(), Event()

    def serve(_request):
        reading.set()
        assert release.wait(5)
        return page(spotify_track())

    upstream.side_effect = serve
    url = "/api/matches/1"
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(api.post, f"{url}/search", json={"query": "Песня Ёлка"})
        try:
            assert reading.wait(3)
            assert api.patch(url, json={"action": "skip"}).status_code == 200
        finally:
            release.set()
        assert future.result(timeout=3).json()["status"] == "SKIPPED"
    assert api.get(url).json()["candidates"][0]["id"] == LINKED_TRACK


def test_custom_search_paginates_within_budget(api: TestClient, upstream: Mock) -> None:
    upstream.side_effect = [
        httpx.Response(
            200, json={"tracks": {"items": [], "next": "https://unused.invalid/"}}
        )
        for _ in range(2)
    ]
    reply = api.post("/api/matches/2/search", json={"query": "другая версия"})
    assert reply.status_code == 200
    assert reply.json()["search_attempts"] == 2
    assert reply.json()["status"] == "NOT_FOUND"
    calls = [call.args[0].url.params for call in upstream.call_args_list]
    assert [(params["q"], params["offset"]) for params in calls] == [
        ("другая версия", "0"),
        ("другая версия", "10"),
    ]


def test_invalid_catalog_object_does_not_replace_a_saved_choice(
    api: TestClient, upstream: Mock
) -> None:
    url = "/api/matches/1"
    before = api.patch(
        url, json={"action": "select", "candidate_id": ALTERNATIVE}
    ).json()
    upstream.side_effect = [httpx.Response(200, json=spotify_track(type="album"))]
    reply = api.patch(
        url, json={"action": "select", "spotify_track": f"spotify:track:{LINKED_TRACK}"}
    )
    assert reply.status_code == 502
    assert reply.json() == {"error": {"code": "spotify_invalid_response"}}
    assert api.get(url).json() == before


def test_review_advances_by_track_id_after_current_result_leaves_attention(
    api: TestClient, upstream: Mock
) -> None:
    url = "/api/migrations/1/tracks"
    detail = api.get("/api/matches/1").json()
    assert detail["track"]["versions"] == ["live"]
    first_track_id = detail["track"]["id"]
    assert api.patch("/api/matches/1", json={"action": "skip"}).status_code == 200

    next_page = api.get(url, params={"after_track_id": first_track_id, "limit": 1})
    assert next_page.status_code == 200
    assert next_page.json()["migration_status"] == "AWAITING_REVIEW"
    assert listed_ids(next_page.json()) == [2]
    assert listed_ids(api.get(url, params={"after_track_id": 3}).json()) == []
    upstream.assert_not_called()


def pause_matching(api, status="PAUSED", deadline=None):
    with api.app.state.migration_worker.write() as session:
        job = session.get_one(Migration, 1)
        job.status = status
        job.resume_at = deadline
        job.phase = "MATCHING"


def test_quota_local_decisions_timer_conflict_and_atomic_bulk(api, upstream):
    pause_matching(api, "WAITING_QUOTA", time() + 3600)
    url = "/api/migrations/1"
    before = api.get(url + "/progress").json()
    listing = api.get(url + "/tracks").json()
    assert listing["local_review"] and listing["resume_at"] == before["resume_at"]
    first, second = [api.get("/api/matches/1").json() for _ in range(2)]
    selected = api.patch(
        "/api/matches/1",
        json={
            "action": "select",
            "spotify_track": f"spotify:track:{ALTERNATIVE}",
            "version": first["version"],
        },
    ).json()
    assert selected["target_track_id"] == ALTERNATIVE and selected["version"] == 1
    conflict = api.patch(
        "/api/matches/1", json={"action": "skip", "version": second["version"]}
    )
    assert (
        conflict.status_code == 409
        and conflict.json()["error"]["code"] == "match_version_conflict"
    )
    body = {"match_ids": [2, 1], "versions": {"1": 0, "2": 0}}
    assert api.post(url + "/matches/skip", json=body).status_code == 409
    assert api.get("/api/matches/2").json()["version"] == 0
    body["versions"]["1"] = 1
    assert api.post(url + "/matches/search", json=body).status_code == 409
    assert api.post("/api/matches/1/search").status_code == 409
    assert api.post(url + "/matches/skip", json=body).status_code == 200
    reset = api.patch("/api/matches/1", json={"action": "reset", "version": 2}).json()
    assert reset["status"] == "REVIEW_REQUIRED" and reset["version"] == 3
    assert listed_ids(api.get(url + "/tracks?after_track_id=1").json()) == [3]
    assert api.get(url + "/preview").status_code == 409
    after = api.get(url + "/progress").json()
    assert (
        after["status"] == "WAITING_QUOTA" and before["resume_at"] == after["resume_at"]
    )
    upstream.assert_not_called()


def test_reference_and_decisions_survive_restart_and_quota(
    api, upstream, wait_for_migration
):
    pause_matching(api)
    path = "/api/matches/2"
    url = "/api/migrations/1/resume"
    payload = {
        "action": "select",
        "version": 0,
        "spotify_track": f"https://open.spotify.com/track/{LINKED_TRACK}?si=test",
        "local_only": True,
    }
    assert (
        api.patch(
            path, json={**payload, "spotify_track": "spotify:album:" + LINKED_TRACK}
        ).status_code
        == 400
    )
    pending = api.patch(path, json=payload).json()
    assert (
        pending["target_track_id"] is None
        and pending["pending_spotify_id"] == LINKED_TRACK
    )
    assert pending["status"] == "REVIEW_REQUIRED" and not pending["manually_selected"]
    assert (
        api.patch(
            "/api/matches/1",
            json={"action": "select", "candidate_id": ALTERNATIVE, "version": 0},
        ).status_code
        == 200
    )
    assert (
        api.patch("/api/matches/3", json={"action": "skip", "version": 0}).status_code
        == 200
    )
    api.app.state.migration_worker.close()
    with TestClient(create_app()) as restarted:
        assert restarted.get(path).json() == pending
        stale = restarted.patch(path, json={"action": "skip", "version": 0})
        assert (
            stale.status_code == 409
            and stale.json()["error"]["code"] == "match_version_conflict"
        )
        assert restarted.get(path).json() == pending
        assert restarted.get("/api/migrations/1").json()["remaining"] == 1
        upstream.assert_not_called()
        upstream.side_effect = [
            httpx.Response(429, json={"error": {"reason": "QUOTA_EXCEEDED"}}),
            httpx.Response(200, json=spotify_track()),
        ]
        assert restarted.post(url).status_code == 202
        wait_for_migration(restarted, 1, "WAITING_QUOTA")
        assert restarted.get(path).json() == pending
        assert restarted.post(url).status_code == 202
        wait_for_migration(restarted, 1, "AWAITING_REVIEW")
        checked = restarted.get(path).json()
        assert (
            checked["target_track_id"] == LINKED_TRACK and checked["manually_selected"]
        )
        assert checked["pending_spotify_id"] is None and checked["version"] == 2
        assert restarted.get("/api/matches/1").json()["target_track_id"] == ALTERNATIVE
        assert restarted.get("/api/matches/3").json()["status"] == "SKIPPED"
        assert restarted.patch(path, json={**payload, "version": 2}).status_code == 409
        assert [c.args[0].url.path for c in upstream.call_args_list] == [
            "/v1/tracks/" + LINKED_TRACK
        ] * 2


def test_invalid_pending_reference_goes_back_to_review(
    api, upstream, wait_for_migration
):
    pause_matching(api)
    path = "/api/matches/2"
    api.patch(
        path,
        json={
            "action": "select",
            "spotify_track": "spotify:track:" + LINKED_TRACK,
            "version": 0,
        },
    )
    upstream.side_effect = [httpx.Response(404)]
    api.post("/api/migrations/1/resume")
    wait_for_migration(api, 1, "AWAITING_REVIEW")
    detail = api.get(path).json()
    assert (
        detail["reasons"] == ["reference_unavailable"]
        and detail["target_track_id"] is None
    )
    assert detail["pending_spotify_id"] is None
    upstream.assert_called_once()


def test_pause_during_pending_link_never_overwrites_skip(
    api, upstream, wait_for_migration
):
    pause_matching(api)
    path = "/api/matches/2"
    url = "/api/migrations/1"
    api.patch(
        path,
        json={
            "action": "select",
            "spotify_track": "spotify:track:" + LINKED_TRACK,
            "version": 0,
        },
    )
    started, release = Event(), Event()

    def respond(request):
        started.set()
        assert release.wait(5)
        return httpx.Response(200, json=spotify_track())

    upstream.side_effect = respond
    api.post(url + "/resume")
    try:
        assert started.wait(3)
        api.post(url + "/pause")
        assert api.patch(path, json={"action": "skip", "version": 1}).status_code == 200
    finally:
        release.set()
    api.app.state.migration_worker.wait_for_migrations({1})
    api.post(url + "/resume")
    wait_for_migration(api, 1, "AWAITING_REVIEW")
    assert api.get(path).json()["status"] == "SKIPPED"
    upstream.assert_called_once()


@pytest.mark.parametrize("phase", ["FETCHING", "IMPORTING"])
def test_pause_outside_matching_stays_read_only(api, upstream, phase):
    pause_matching(api)
    with api.app.state.migration_worker.write() as session:
        session.get_one(Migration, 1).phase = phase
    assert not api.get("/api/migrations/1/tracks").json()["local_review"]
    assert (
        api.patch("/api/matches/1", json={"action": "skip", "version": 0}).status_code
        == 409
    )
    upstream.assert_not_called()
