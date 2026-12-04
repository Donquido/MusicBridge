from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, inspect, select
from sqlalchemy.exc import IntegrityError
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
from app.database.queries import (
    get_connection,
    get_match,
    get_track,
    list_playlist_items,
)

ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"


@pytest.fixture
def database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[Engine, Config]]:
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'test.db'}")
    config = Config(str(ALEMBIC_INI))
    command.upgrade(config, "head")
    engine = create_database_engine()
    try:
        yield engine, config
    finally:
        engine.dispose()


@pytest.fixture
def records(database: tuple[Engine, Config]) -> Iterator[Session]:
    engine, _ = database
    with Session(engine) as session:
        with session.begin():
            session.add_all(
                [
                    Connection(
                        id=1,
                        provider="yandex",
                        external_user_id="123",
                        encrypted_credentials=b"test",
                    ),
                    Connection(
                        id=2,
                        provider="spotify",
                        external_user_id="123",
                        encrypted_credentials=b"test",
                    ),
                    Track(
                        id=1,
                        provider="yandex",
                        source_id="track",
                        title="Song",
                        artists=["Artist"],
                        source_metadata={"explicit": False},
                    ),
                ]
            )
            session.flush()
            session.add_all(
                Migration(
                    id=key,
                    source_connection_id=1,
                    target_connection_id=2,
                    status="CREATED",
                )
                for key in (1, 2)
            )
            session.flush()
            session.add_all(
                [
                    Playlist(
                        id=1,
                        migration_id=1,
                        source_playlist_id="source",
                        target_playlist_id="target",
                        name="List",
                        status="CREATED",
                    ),
                    Playlist(
                        id=2, migration_id=1, name="Liked Songs copy", status="CREATED"
                    ),
                    Match(
                        id=1,
                        migration_id=1,
                        track_id=1,
                        status="MATCHED",
                        target_track_id="song",
                        confidence=99,
                    ),
                    Match(
                        id=2,
                        migration_id=2,
                        track_id=1,
                        status="MATCHED",
                        target_track_id="song",
                        confidence=99,
                    ),
                ]
            )
            session.flush()
            session.add_all(
                PlaylistItem(
                    playlist_id=1,
                    track_id=1,
                    position=position,
                    added_at=datetime(2026, 12, 4),
                )
                for position in (4, 0)
            )
            session.add_all(
                ImportItem(
                    migration_id=1,
                    match_id=1,
                    target_playlist_id="target",
                    source_position=position,
                    status="PENDING",
                )
                for position in (0, 4)
            )
            session.add(ImportItem(migration_id=1, match_id=1, status="PENDING"))
        yield session


def test_initial_migration_matches_models_and_is_reversible(
    database: tuple[Engine, Config],
) -> None:
    engine, config = database
    tables = {
        "connections",
        "migrations",
        "tracks",
        "playlists",
        "playlist_items",
        "matches",
        "import_items",
    }
    assert tables <= set(inspect(engine).get_table_names())
    command.check(config)
    command.downgrade(config, "base")
    assert set(inspect(engine).get_table_names()) == {"alembic_version"}
    command.upgrade(config, "head")
    assert tables <= set(inspect(engine).get_table_names())


def test_each_connection_enforces_wal_and_foreign_keys(
    database: tuple[Engine, Config],
) -> None:
    engine, _ = database
    with engine.connect() as first, engine.connect() as second:
        for connection in (first, second):
            assert (
                connection.exec_driver_sql("PRAGMA journal_mode").scalar_one() == "wal"
            )
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1


def test_read_back_migration_and_ordered_repeats(records: Session) -> None:
    connection = get_connection(records, "spotify", "123")
    assert connection is not None
    assert (connection.id, connection.encrypted_credentials) == (2, b"test")
    migration = records.get(Migration, 1)
    assert migration is not None and migration.created_at is not None
    assert migration.options == {}
    track = get_track(records, "yandex", "track")
    assert track is not None and track.source_metadata == {"explicit": False}
    assert track.artists == ["Artist"]
    match = get_match(records, 1, track.id)
    assert match is not None and match.confidence == 99
    match = get_match(records, 2, track.id)
    assert match is not None and match.id == 2
    assert get_track(records, "yandex", "missing") is None
    items = list_playlist_items(records, 1, limit=1)
    assert [(item.position, item.track_id) for item in items] == [(0, track.id)]
    items = list_playlist_items(records, 1, offset=1)
    assert [(item.position, item.track_id) for item in items] == [(4, track.id)]
    assert items[0].added_at == datetime(2026, 12, 4)
    results = records.scalars(
        select(ImportItem).order_by(ImportItem.source_position)
    ).all()
    assert [result.source_position for result in results] == [None, 0, 4]


@pytest.mark.parametrize(
    ("model", "fields"),
    [
        (
            Connection,
            {
                "provider": "yandex",
                "external_user_id": "123",
                "encrypted_credentials": b"test",
            },
        ),
        (Track, {"provider": "yandex", "source_id": "track", "title": "Duplicate"}),
        (
            Playlist,
            {
                "migration_id": 1,
                "source_playlist_id": "source",
                "name": "Duplicate",
                "status": "CREATED",
            },
        ),
        (
            Playlist,
            {
                "migration_id": 1,
                "source_playlist_id": "other",
                "target_playlist_id": "target",
                "name": "Duplicate",
                "status": "CREATED",
            },
        ),
        (
            Playlist,
            {"migration_id": 1, "name": "Duplicate likes copy", "status": "CREATED"},
        ),
        (PlaylistItem, {"playlist_id": 1, "track_id": 1, "position": 0}),
        (Match, {"migration_id": 1, "track_id": 1, "status": "MATCHED"}),
        (ImportItem, {"migration_id": 1, "match_id": 1, "status": "PENDING"}),
        (
            ImportItem,
            {
                "migration_id": 1,
                "match_id": 1,
                "target_playlist_id": "target",
                "source_position": 0,
                "status": "PENDING",
            },
        ),
    ],
)
def test_unique_keys(records: Session, model: type, fields: dict[str, object]) -> None:
    with (
        pytest.raises(IntegrityError, match="UNIQUE constraint failed"),
        records.begin(),
    ):
        records.add(model(**fields))


@pytest.mark.parametrize(
    "fields",
    [
        {"migration_id": 1, "match_id": 2},
        {
            "migration_id": 2,
            "match_id": 2,
            "target_playlist_id": "target",
            "source_position": 0,
        },
    ],
)
def test_import_references_belong_to_migration(
    records: Session, fields: dict[str, object]
) -> None:
    with (
        pytest.raises(IntegrityError, match="FOREIGN KEY constraint failed"),
        records.begin(),
    ):
        records.add(ImportItem(status="PENDING", **fields))


def test_import_requires_position_for_playlist(records: Session) -> None:
    with (
        pytest.raises(IntegrityError, match="ck_import_items_destination"),
        records.begin(),
    ):
        records.add(
            ImportItem(
                migration_id=1,
                match_id=1,
                target_playlist_id="target",
                status="PENDING",
            )
        )
