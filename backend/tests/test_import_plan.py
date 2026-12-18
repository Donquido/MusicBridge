from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import inspect
from sqlalchemy.orm import Session

from app.database.engine import create_database_engine
from app.database.models import (
    Connection,
    Match,
    Migration,
    Playlist,
    PlaylistItem,
    Track,
)
from app.main import create_app

ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"
PREVIEW = "/api/migrations/1/preview"
IMPORT = "/api/migrations/1/import"
TRACK_A = "A" * 22
TRACK_B = "B" * 22


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> Mock:
    blocked = Mock(side_effect=AssertionError("Import planning must be entirely local"))
    monkeypatch.setattr(httpx.Client, "send", blocked)
    return blocked


@pytest.fixture
def api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, upstream: Mock
) -> Iterator[TestClient]:
    # Exercise plan confirmation independently of the liked-items executor.
    monkeypatch.setattr("app.api.migrations.queue_liked_import", lambda *args: False)
    monkeypatch.setattr(
        "app.api.migrations.queue_playlist_creation", lambda *args: False
    )
    monkeypatch.setattr(
        "app.api.migrations.queue_playlist_filling", lambda *args: False
    )
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'import.db'}")
    monkeypatch.setenv("APP_PORT", "8080")
    command.upgrade(Config(str(ALEMBIC_INI)), "head")
    engine = create_database_engine()
    try:
        with Session(engine) as session, session.begin():
            session.add_all(
                [
                    Connection(
                        id=1,
                        provider="yandex",
                        external_user_id="source",
                        encrypted_credentials=b"test",
                    ),
                    Connection(
                        id=2,
                        provider="spotify",
                        external_user_id="target",
                        encrypted_credentials=b"test",
                    ),
                ]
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
            session.add_all(
                [
                    Playlist(
                        id=1,
                        migration_id=1,
                        source_playlist_id="liked_tracks",
                        name="Мне нравится",
                        status="FETCHED",
                    ),
                    Playlist(
                        id=2,
                        migration_id=1,
                        source_playlist_id="7",
                        name="Original list",
                        description="Original description",
                        status="FETCHED",
                    ),
                    Playlist(
                        id=3,
                        migration_id=1,
                        source_playlist_id="8",
                        name="Empty list",
                        status="FETCHED",
                    ),
                ]
            )
            session.add_all(
                Track(id=i, provider="yandex", source_id=str(i), title=f"Track {i}")
                for i in range(1, 9)
            )
            session.flush()
            session.add_all(
                PlaylistItem(
                    playlist_id=playlist_id,
                    position=position,
                    track_id=track_id,
                    available=track_id not in (4, None),
                )
                for playlist_id, tracks in (
                    (1, [1, 2, 3, 4, None, 5, 6, 7]),
                    (2, [1, 5, 2, 1, 8]),
                )
                for position, track_id in enumerate(tracks)
            )
            session.add_all(
                [
                    Match(
                        id=i,
                        migration_id=1,
                        track_id=i,
                        status="MATCHED",
                        target_track_id=TRACK_A,
                    )
                    for i in [1, 2, 4]
                ]
            )
            session.add_all(
                [
                    Match(
                        id=3,
                        migration_id=1,
                        track_id=3,
                        status="REVIEW_REQUIRED",
                        candidates=[{"id": TRACK_B, "score": 84.0}],
                    ),
                    Match(id=5, migration_id=1, track_id=5, status="NOT_FOUND"),
                    Match(
                        id=6,
                        migration_id=1,
                        track_id=6,
                        status="ERROR",
                        error_message="spotify_unavailable",
                    ),
                    Match(
                        id=7,
                        migration_id=1,
                        track_id=7,
                        status="SKIPPED",
                        manually_selected=True,
                    ),
                    Match(id=8, migration_id=1, track_id=8, status="MATCHED"),
                ]
            )
    finally:
        engine.dispose()
    with TestClient(create_app()) as client:
        yield client
    upstream.assert_not_called()


def stored_plan(api: TestClient) -> dict | None:
    with Session(api.app.state.database_engine) as session:
        return session.get_one(Migration, 1).confirmed_import


def resolve_review(api: TestClient, action: str = "skip") -> None:
    decision = {"action": action}
    if action == "select":
        decision["candidate_id"] = TRACK_B
    assert api.patch("/api/matches/3", json=decision).status_code == 200


def test_preview_counts_source_positions_and_destinations_without_side_effects(
    api: TestClient,
) -> None:
    default = api.get(PREVIEW).json()
    assert default["status"] == "AWAITING_REVIEW"
    assert (
        default["total_positions"],
        default["ready_positions"],
        default["destination_items"],
    ) == (13, 5, 4)
    assert default["excluded"] == {
        "REVIEW_REQUIRED": 1,
        "UNAVAILABLE": 2,
        "NOT_FOUND": 2,
        "ERROR": 2,
        "SKIPPED": 1,
    }
    assert default["blockers"] == ["review_required"]
    assert default["can_confirm"] is False
    assert default["confirmed"] is False
    likes, playlist, empty = default["collections"]
    assert likes["destinations"] == [
        {
            "kind": "liked_songs",
            "name": "Liked Songs",
            "description": None,
            "public": None,
            "item_count": 1,
        }
    ]
    assert playlist["destinations"] == [
        {
            "kind": "private_playlist",
            "name": "Original list",
            "description": "Original description",
            "public": False,
            "item_count": 3,
        }
    ]
    assert empty["total_positions"] == empty["destinations"][0]["item_count"] == 0

    copy = api.get(PREVIEW, params={"copy_likes_to_playlist": True}).json()
    assert copy["destination_items"] == 6 and copy["ready_positions"] == 5
    assert copy["collections"][0]["destinations"][1]["item_count"] == 2
    assert copy["preview_token"] != default["preview_token"]
    assert api.get(PREVIEW).json() == default
    assert stored_plan(api) is None


def test_confirmation_rejects_unreviewed_stale_and_modified_destinations(
    api: TestClient,
) -> None:
    initial = api.get(PREVIEW).json()
    assert api.post(IMPORT, json={}).status_code == 422
    blocked = api.post(IMPORT, json={"preview_token": initial["preview_token"]})
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "import_plan_blocked"
    resolve_review(api, "select")
    changed = api.post(IMPORT, json={"preview_token": initial["preview_token"]})
    assert changed.status_code == 409
    assert changed.json()["error"]["code"] == "import_preview_changed"

    latest = api.get(PREVIEW).json()
    assert latest["can_confirm"] is True
    assert latest["ready_positions"] == 6
    wrong_destinations = api.post(
        IMPORT,
        json={"preview_token": latest["preview_token"], "copy_likes_to_playlist": True},
    )
    assert wrong_destinations.status_code == 409
    assert wrong_destinations.json()["error"]["code"] == "import_preview_changed"
    assert stored_plan(api) is None


def test_confirmation_freezes_order_and_decisions_across_retries_and_restart(
    api: TestClient,
) -> None:
    resolve_review(api, "select")
    selection = {"copy_likes_to_playlist": True}
    draft = api.get(PREVIEW, params=selection).json()
    payload = {**selection, "preview_token": draft["preview_token"]}
    barrier = Barrier(2)

    def confirm():
        barrier.wait(timeout=5)
        return api.post(IMPORT, json=payload)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = [
            future.result(timeout=5)
            for future in (pool.submit(confirm), pool.submit(confirm))
        ]
    assert first.status_code == second.status_code == 200
    receipt = first.json()
    assert receipt == second.json()
    assert receipt["status"] == "READY"
    assert receipt["confirmed"] is True
    assert receipt["can_confirm"] is False
    assert receipt["destination_items"] == 8

    saved = stored_plan(api)
    assert saved["preview_token"] == draft["preview_token"]
    assert saved["plan"]["target_account_id"] == "target"
    likes, playlist, _ = saved["plan"]["collections"]
    assert [item["source_positions"] for item in likes["destinations"]] == [
        [0, 2],
        [0, 1, 2],
    ]
    assert playlist["destinations"][0]["source_positions"] == [0, 2, 3]
    assert [playlist["positions"][i]["target_track_id"] for i in [0, 2, 3]] == [
        TRACK_A
    ] * 3
    assert likes["positions"][2]["match_id"] == 3
    assert likes["positions"][2]["manually_selected"] is True
    assert likes["positions"][2]["target_track_id"] == TRACK_B
    assert likes["positions"][6]["error"] == "spotify_unavailable"

    assert api.patch("/api/matches/3", json={"action": "skip"}).status_code == 409
    assert api.post("/api/matches/3/search").status_code == 409
    assert api.post("/api/migrations/1/retry").status_code == 409
    assert (
        api.post(IMPORT, json={**payload, "copy_likes_to_playlist": False}).status_code
        == 409
    )

    # Later changes to operational rows cannot alter a stored plan or its receipt.
    with api.app.state.migration_worker.write() as session:
        session.get_one(Playlist, 2).name = "A different name"
        session.get_one(Match, 3).target_track_id = "C" * 22
    with TestClient(create_app()) as restarted:
        assert restarted.get(PREVIEW).json() == receipt
        assert restarted.post(IMPORT, json=payload).json() == receipt
        assert stored_plan(restarted) == saved
        assert (
            restarted.post("/api/migrations/1/cancel").json()["status"] == "CANCELLED"
        )
        assert restarted.post(IMPORT, json=payload).status_code == 409
        assert stored_plan(restarted) == saved


@pytest.mark.parametrize(
    "status", ["CREATED", "PAUSED", "FAILED", "CANCELLED", "READY"]
)
def test_confirmation_requires_review_or_a_matching_receipt(
    api: TestClient, status: str
) -> None:
    draft = api.get(PREVIEW).json()
    with api.app.state.migration_worker.write() as session:
        session.get_one(Migration, 1).status = status
    assert api.get(PREVIEW).status_code == 409
    response = api.post(IMPORT, json={"preview_token": draft["preview_token"]})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "migration_invalid_transition"
    assert stored_plan(api) is None


def test_pending_matches_and_disconnected_destination_block_confirmation(
    api: TestClient,
) -> None:
    resolve_review(api)
    with api.app.state.migration_worker.write() as session:
        session.delete(session.get_one(Match, 2))
        session.get_one(Connection, 2).encrypted_credentials = b""
    draft = api.get(PREVIEW).json()
    assert draft["excluded"]["PENDING"] == 2
    assert draft["blockers"] == [
        "matching_incomplete",
        "spotify_connection_unavailable",
    ]
    assert (
        api.post(IMPORT, json={"preview_token": draft["preview_token"]}).status_code
        == 409
    )
    assert stored_plan(api) is None


def test_optional_liked_copy_requires_likes_in_snapshot(api: TestClient) -> None:
    with api.app.state.migration_worker.write() as session:
        session.get_one(Playlist, 1).source_playlist_id = "9"
    response = api.get(PREVIEW, params={"copy_likes_to_playlist": True})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "import_likes_not_selected"
    assert stored_plan(api) is None


def test_0005_adds_plan_storage_without_creating_import_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'old.db'}")
    config = Config(str(ALEMBIC_INI))
    command.upgrade(config, "0004")
    engine = create_database_engine()
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "INSERT INTO connections (provider, external_user_id, encrypted_credentials) "
                "VALUES ('yandex', 'y', X'01'), ('spotify', 's', X'02')"
            )
            connection.exec_driver_sql(
                "INSERT INTO migrations (source_connection_id, target_connection_id, status, options) "
                "VALUES (1, 2, 'AWAITING_REVIEW', '{}')"
            )
        command.upgrade(config, "0005")
        assert "import_items" not in inspect(engine).get_table_names()
        with Session(engine) as session:
            migration = session.get_one(Migration, 1)
            assert migration.status == "AWAITING_REVIEW"
            assert migration.confirmed_import is None
        command.downgrade(config, "0004")
        assert "confirmed_import" not in {
            col["name"] for col in inspect(engine).get_columns("migrations")
        }
    finally:
        engine.dispose()


def test_replacing_a_candidate_invalidates_preview_even_when_counts_are_unchanged(
    api: TestClient,
) -> None:
    resolve_review(api, "select")
    before = api.get(PREVIEW).json()
    with api.app.state.migration_worker.write() as session:
        match = session.get_one(Match, 3)
        match.candidates = [*match.candidates, {"id": "C" * 22, "score": 83.0}]
    response = api.patch(
        "/api/matches/3", json={"action": "select", "candidate_id": "C" * 22}
    )
    assert response.status_code == 200
    after = api.get(PREVIEW).json()
    assert after["ready_positions"] == before["ready_positions"]
    assert after["destination_items"] == before["destination_items"]
    assert after["preview_token"] != before["preview_token"]
    assert (
        api.post(IMPORT, json={"preview_token": before["preview_token"]}).status_code
        == 409
    )
    assert (
        api.post(IMPORT, json={"preview_token": after["preview_token"]}).status_code
        == 200
    )
    assert (
        stored_plan(api)["plan"]["collections"][0]["positions"][2]["target_track_id"]
        == "C" * 22
    )


def test_saved_liked_copy_is_used_by_default_in_preview_and_confirmation(
    api: TestClient,
) -> None:
    with api.app.state.migration_worker.write() as session:
        migration = session.get_one(Migration, 1)
        migration.options = {**migration.options, "copy_likes_to_playlist": True}
    resolve_review(api, "select")
    standard = api.get(PREVIEW).json()
    assert standard["copy_likes_to_playlist"] is True
    assert len(standard["collections"][0]["destinations"]) == 2
    overridden = api.get(PREVIEW, params={"copy_likes_to_playlist": False}).json()
    assert overridden["preview_token"] != standard["preview_token"]
    result = api.post(IMPORT, json={"preview_token": standard["preview_token"]})
    assert result.status_code == 200 and result.json()["copy_likes_to_playlist"] is True


def test_reselecting_same_candidate_invalidates_preview(api):
    resolve_review(api, "select")
    token = api.get(PREVIEW).json()["preview_token"]
    assert (
        api.patch("/api/matches/3", json={"action": "reset", "version": 1}).status_code
        == 200
    )
    resolve_review(api, "select")
    result = api.post(IMPORT, json={"preview_token": token})
    assert (
        result.status_code == 409
        and result.json()["error"]["code"] == "import_preview_changed"
    )


def order(api, playlist_id=2, view="compare", **params):
    response = api.get(
        "/api/migrations/1/tracks",
        params={"playlist_id": playlist_id, "order_view": view, **params},
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_order_matches_import_with_repeats_and_late_choice(api):
    with api.app.state.migration_worker.write() as session:
        session.add(
            Playlist(
                id=4,
                migration_id=1,
                source_playlist_id="9",
                name="A B A C",
                status="FETCHED",
            )
        )
        session.flush()
        session.add_all(
            PlaylistItem(playlist_id=4, position=i, track_id=t)
            for i, t in enumerate([1, 3, 1, 2])
        )
        session.get_one(Match, 2).target_track_id = "C" * 22
    resolve_review(api)
    compare = order(api, 4)
    assert [r["target_position"] for r in compare["items"]] == [0, None, 1, 2]
    assert [r["position"] for r in order(api, 4, order_filter="repeats")["items"]] == [
        0,
        2,
    ]
    assert order(api, 4, order_filter="gaps")["items"][0]["decision"] == "SKIPPED"
    compact = order(api, 4, "spotify", limit=2, offset=1)
    assert compact["total"] == 3
    assert [(r["position"], r["target_position"]) for r in compact["items"]] == [
        (2, 1),
        (3, 2),
    ]
    resolve_review(api, "select")
    updated = order(api, 4, "spotify", changed_track_id=1)
    assert [(g["playlist_id"], g["positions"]) for g in updated["affected"]] == [
        (1, [0]),
        (2, [0, 3]),
        (4, [0, 2]),
    ]
    assert [r["match"]["target_track_id"] for r in updated["items"]] == [
        TRACK_A,
        TRACK_B,
        TRACK_A,
        "C" * 22,
    ]
    assert [r["target_position"] for r in updated["items"]] == [0, 1, 2, 3]
    assert stored_plan(api) is None
    preview = api.get(PREVIEW).json()
    assert (
        preview["collections"][-1]["destinations"][0]["item_count"]
        == updated["destination_total"]
    )
    assert api.post(IMPORT, json={"preview_token": preview["preview_token"]}).is_success
    assert stored_plan(api)["plan"]["collections"][-1]["destinations"][0][
        "source_positions"
    ] == [0, 1, 2, 3]


def test_order_likes_empty_and_missing_slots(api):
    likes = order(api, 1)
    assert not likes["ordered"] and likes["destination_total"] == 1
    assert all(r["target_position"] is None for r in likes["items"])
    assert likes["items"][1]["decision"] == "DUPLICATE_LIKE"
    assert (
        likes["items"][4]["track"] is None
        and likes["items"][4]["decision"] == "UNAVAILABLE"
    )
    copy = order(api, 1, "spotify", copy_likes_to_playlist=True)
    assert copy["total"] == 2 and copy["liked_total"] == 1
    assert [r["target_position"] for r in copy["items"]] == [0, 1]
    assert order(api, 3)["items"] == []
    assert order(api, 2)["items"][-1]["error"] == "target_track_missing"
    assert stored_plan(api) is None


def test_order_10000_positions_keeps_absolute_numbers_across_pages(api):
    with api.app.state.migration_worker.write() as session:
        session.execute(
            PlaylistItem.__table__.insert(),
            [
                {"playlist_id": 3, "track_id": 5 if i == 49 else 1, "position": i}
                for i in range(10000)
            ],
        )
    compare = order(api, 3, limit=2, offset=49)
    assert compare["source_total"] == 10000
    assert [r["target_position"] for r in compare["items"]] == [None, 49]
    page = order(api, 3, "spotify", limit=50, offset=9950, changed_track_id=1)
    assert page["total"] == 9999 and len(page["items"]) == 49
    assert page["items"][-1]["target_position"] == 9998
    assert (
        page["items"][-1]["position"] == 9999
        and page["items"][-1]["occurrences"] == 9999
    )
    assert (
        page["affected"][-1]["count"] == 9999
        and len(page["affected"][-1]["positions"]) == 8
    )
    assert order(api, 3, order_filter="gaps")["total"] == 1


def test_order_private_copy_selection_is_part_of_confirmation(api):
    resolve_review(api)
    default = api.get(PREVIEW).json()
    response = api.get(PREVIEW, params={"copy_likes_to_playlist": True}).json()
    assert response["preview_token"] != default["preview_token"]
    like_copy = order(api, 1, "spotify", copy_likes_to_playlist=True)
    assert (
        response["collections"][0]["destinations"][1]["item_count"]
        == like_copy["total"]
    )
    assert (
        api.post(
            IMPORT,
            json={
                "preview_token": default["preview_token"],
                "copy_likes_to_playlist": True,
            },
        ).status_code
        == 409
    )
    assert stored_plan(api) is None
    assert api.post(
        IMPORT,
        json={
            "preview_token": response["preview_token"],
            "copy_likes_to_playlist": True,
        },
    ).is_success
    assert stored_plan(api)["plan"]["collections"][0]["destinations"][1][
        "source_positions"
    ] == [row["position"] for row in like_copy["items"]]
