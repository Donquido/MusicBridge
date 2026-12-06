import json
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock

import pytest
from alembic import command
from alembic.config import Config
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from requests.exceptions import Timeout
from sqlalchemy import func, inspect, select
from sqlalchemy.orm import Session

from app.database.engine import create_database_engine
from app.database.models import Migration, Playlist, PlaylistItem, Track
from app.database.queries import create_connection
from app.main import create_app

ROOT = Path(__file__).resolve().parents[1]
YANDEX = "https://api.music.yandex.net"
SELECTION = {"source_connection_id": 1, "target_connection_id": 2}


def response(result: object) -> Mock:
    return Mock(status_code=200, content=json.dumps({"result": result}).encode())


def entry(track_id: int, **fields: object) -> dict[str, object]:
    return {"id": str(track_id), **fields}


def track(track_id: int, **fields: object) -> dict[str, object]:
    return {
        "id": str(track_id),
        "title": f"Track {track_id}",
        "artists": [{"id": 5, "name": "First"}, {"id": 6, "name": "Second"}],
        "durationMs": 180000,
        **fields,
    }


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> Mock:
    request = Mock(side_effect=AssertionError("Unexpected Yandex request"))
    monkeypatch.setattr("requests.request", request)

    def unexpected_spotify(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("Source snapshots do not contact Spotify")

    monkeypatch.setattr("httpx.Client.send", unexpected_spotify)
    return request


@pytest.fixture
def database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'source.db'}")
    monkeypatch.setenv("APP_PORT", "8080")
    monkeypatch.setenv("LOG_LEVEL", "INFO")
    monkeypatch.setenv("ENCRYPTION_KEY", Fernet.generate_key().decode())
    return Config(str(ROOT / "alembic.ini"))


@pytest.fixture
def api(database: Config, upstream: Mock) -> Iterator[TestClient]:
    command.upgrade(database, "head")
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
            create_connection(
                session,
                provider="spotify",
                external_user_id="spotify-id",
                credentials=b"mock-spotify",
            )
    finally:
        engine.dispose()

    with TestClient(create_app()) as client:
        yield client


def test_all_collections_keep_positions_repeats_and_source_metadata(
    api: TestClient, upstream: Mock
) -> None:
    upstream.side_effect = [
        response(
            [
                {"kind": 7, "title": "Listed title", "cover": None},
                {"kind": 8, "title": "Empty", "trackCount": 0, "cover": None},
            ]
        ),
        response(
            {"library": {"tracks": [entry(11, timestamp="2026-12-05T05:30:00+03:00")]}}
        ),
        response(
            [
                track(
                    11,
                    albums=[{"id": 77, "title": "First album"}],
                    isrc="USAAA0600001",
                    version="Live",
                    explicit=False,
                    coverUri="avatars.yandex.net/cover/%%",
                )
            ]
        ),
        response(
            {
                "title": "Original title",
                "description": "Original description",
                "trackCount": 4,
                "tracks": [
                    entry(11, albumId=77),
                    entry(22),
                    entry(11, albumId=88),
                    None,
                ],
            }
        ),
        response([track(22, available=False)]),
        response({"title": "Empty", "trackCount": 0, "tracks": []}),
    ]
    reply = api.post(
        "/api/migrations",
        json={**SELECTION, "include_likes": True, "all_playlists": True},
    )
    assert reply.status_code == 201
    migration = reply.json()
    assert migration["status"] == "CREATED"
    assert migration["options"]["playlist_ids"] == ["7", "8"]
    liked, playlist, empty = migration["collections"]
    assert [item["track_count"] for item in (liked, playlist, empty)] == [1, 4, 0]
    assert playlist["name"] == "Original title"
    assert playlist["description"] == "Original description"
    url = f"/api/migrations/{migration['id']}"
    assert api.get(url).json() == migration
    likes = api.get(f"{url}/tracks", params={"playlist_id": liked["id"]}).json()[
        "items"
    ]
    assert likes[0]["added_at"] == "2026-12-05T02:30:00"
    items = api.get(f"{url}/tracks", params={"playlist_id": playlist["id"]}).json()[
        "items"
    ]
    assert [item["position"] for item in items] == [0, 1, 2, 3]
    assert [
        item["track"]["source_id"] if item["track"] else None for item in items
    ] == ["11", "22", "11", None]
    assert [item["available"] for item in items] == [True, False, True, False]
    assert [items[i]["source_album_id"] for i in (0, 2)] == ["77", "88"]
    original = items[0]["track"]
    assert original == items[2]["track"] == likes[0]["track"]
    assert original == {
        "id": original["id"],
        "source_id": "11",
        "title": "Track 11",
        "artists": ["First", "Second"],
        "album": "First album",
        "duration_ms": 180000,
        "isrc": "USAAA0600001",
        "version": "Live",
        "explicit": False,
        "cover_url": "https://avatars.yandex.net/cover/400x400",
        "source_url": "https://music.yandex.ru/album/77/track/11",
    }
    assert (
        api.get(f"{url}/tracks", params={"playlist_id": empty["id"]}).json()["items"]
        == []
    )
    with Session(api.app.state.database_engine) as session:
        assert session.scalar(select(func.count()).select_from(Track)) == 2
    assert [call.args for call in upstream.call_args_list] == [
        ("GET", f"{YANDEX}/users/123/playlists/list"),
        ("GET", f"{YANDEX}/users/123/likes/tracks"),
        ("POST", f"{YANDEX}/tracks"),
        ("GET", f"{YANDEX}/users/123/playlists/7"),
        ("POST", f"{YANDEX}/tracks"),
        ("GET", f"{YANDEX}/users/123/playlists/8"),
    ]
    assert [
        call.kwargs["data"]["track-ids"]
        for call in upstream.call_args_list
        if call.args[0] == "POST"
    ] == [
        ["11"],
        ["22"],
    ]


def test_selected_playlists_read_all_batches_and_keep_final_partial_batch(
    api: TestClient, upstream: Mock
) -> None:
    ids = list(range(1, 104))
    upstream.side_effect = [
        response(
            [
                {"kind": 7, "title": "Selected", "cover": None},
                {"kind": 8, "title": "Other", "cover": None},
            ]
        ),
        response({"trackCount": 103, "tracks": [entry(i) for i in ids]}),
        response([track(i) for i in reversed(ids[:50])]),
        response([track(i) for i in reversed(ids[50:100])]),
        response([track(102), track(101)]),
    ]
    created = api.post(
        "/api/migrations", json={**SELECTION, "playlist_ids": ["7", "7"]}
    )
    assert created.status_code == 201
    migration = created.json()
    assert migration["options"]["playlist_ids"] == ["7"]
    (playlist,) = migration["collections"]
    assert playlist["track_count"] == 103
    last = api.get(
        f"/api/migrations/{migration['id']}/tracks",
        params={"playlist_id": playlist["id"], "offset": 100, "limit": 10},
    ).json()["items"]
    assert [item["track"]["source_id"] for item in last] == ["101", "102", "103"]
    assert [item["position"] for item in last] == [100, 101, 102]
    assert [item["available"] for item in last] == [True, True, False]
    assert [
        len(call.kwargs["data"]["track-ids"]) for call in upstream.call_args_list[2:]
    ] == [50, 50, 3]


@pytest.mark.parametrize(
    ("failed_collection", "status", "code"),
    [
        (
            response({"trackCount": 5, "tracks": [entry(11)]}),
            502,
            "yandex_incomplete_collection",
        ),
        (Timeout("test timeout"), 504, "yandex_timeout"),
    ],
)
def test_incomplete_or_failed_fetch_rolls_back_entire_snapshot(
    api: TestClient,
    upstream: Mock,
    failed_collection: Mock | Exception,
    status: int,
    code: str,
) -> None:
    upstream.side_effect = [
        response(
            [
                {"kind": 7, "title": "First", "cover": None},
                {"kind": 8, "title": "Second", "cover": None},
            ]
        ),
        response({"tracks": [entry(11)]}),
        response([track(11)]),
        failed_collection,
    ]
    result = api.post("/api/migrations", json={**SELECTION, "all_playlists": True})
    assert result.status_code == status
    assert result.json() == {"error": {"code": code}}
    with Session(api.app.state.database_engine) as session:
        for model in (Migration, Playlist, PlaylistItem, Track):
            assert session.scalar(select(func.count()).select_from(model)) == 0


def test_rejects_empty_selection_and_unknown_playlist(
    api: TestClient, upstream: Mock
) -> None:
    assert api.post("/api/migrations", json=SELECTION).status_code == 422
    assert (
        api.post(
            "/api/migrations",
            json={**SELECTION, "all_playlists": True, "playlist_ids": ["7"]},
        ).status_code
        == 422
    )
    upstream.assert_not_called()
    upstream.side_effect = [response([{"kind": 8, "title": "Other", "cover": None}])]
    result = api.post("/api/migrations", json={**SELECTION, "playlist_ids": ["7"]})
    assert result.status_code == 404
    assert result.json() == {"error": {"code": "yandex_playlist_not_found"}}
    upstream.assert_called_once()


def test_alembic_installs_only_source_tables_in_0002(database: Config) -> None:
    command.upgrade(database, "head")
    command.check(database)
    engine = create_database_engine()
    try:
        assert set(inspect(engine).get_table_names()) == {
            "alembic_version",
            "connections",
            "migrations",
            "tracks",
            "playlists",
            "playlist_items",
        }
        command.downgrade(database, "0001")
        assert set(inspect(engine).get_table_names()) == {
            "alembic_version",
            "connections",
        }
    finally:
        engine.dispose()


def test_full_likes_snapshot_preserves_last_entry_and_reuses_later_inline_track(
    api: TestClient, upstream: Mock
) -> None:
    upstream.side_effect = [
        response([{"kind": 7, "title": "Selected", "cover": None}]),
        response({"library": {"tracks": [entry(i) for i in range(1, 102)]}}),
        response([track(i) for i in range(1, 51)]),
        response([track(i) for i in range(51, 101)]),
        response([]),
        response({"tracks": [entry(101, track=track(101, isrc="USAAA0600001"))]}),
    ]
    reply = api.post(
        "/api/migrations",
        json={**SELECTION, "include_likes": True, "playlist_ids": ["7"]},
    )
    assert reply.status_code == 201
    snapshot = reply.json()
    likes, playlist = snapshot["collections"]
    url = f"/api/migrations/{snapshot['id']}/tracks"
    assert likes["track_count"] == 101
    (old,) = api.get(url, params={"playlist_id": likes["id"], "offset": 100}).json()[
        "items"
    ]
    (current,) = api.get(url, params={"playlist_id": playlist["id"]}).json()["items"]
    assert old["track"]["source_id"] == "101" and old["available"] is False
    assert old["track"]["id"] == current["track"]["id"]
    assert current["available"] is True and current["track"]["isrc"] == "USAAA0600001"
    assert upstream.call_args_list[-1].args == (
        "GET",
        f"{YANDEX}/users/123/playlists/7",
    )
