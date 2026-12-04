from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Connection(Base):
    __tablename__ = "connections"
    __table_args__ = (
        UniqueConstraint("provider", "external_user_id", name="uq_connections_account"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str]
    external_user_id: Mapped[str]
    display_name: Mapped[str | None]
    encrypted_credentials: Mapped[bytes] = mapped_column(deferred=True)
    created_at: Mapped[datetime] = mapped_column(
        server_default=func.current_timestamp()
    )
    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.current_timestamp(), onupdate=func.current_timestamp()
    )


class Migration(Base):
    __tablename__ = "migrations"

    id: Mapped[int] = mapped_column(primary_key=True)
    source_connection_id: Mapped[int] = mapped_column(ForeignKey("connections.id"))
    target_connection_id: Mapped[int] = mapped_column(ForeignKey("connections.id"))
    status: Mapped[str]
    options: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    error_message: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(
        server_default=func.current_timestamp()
    )
    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.current_timestamp(), onupdate=func.current_timestamp()
    )
    completed_at: Mapped[datetime | None]


class Track(Base):
    __tablename__ = "tracks"
    __table_args__ = (
        UniqueConstraint("provider", "source_id", name="uq_tracks_source"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str]
    source_id: Mapped[str]
    title: Mapped[str]
    artists: Mapped[list[str]] = mapped_column(JSON, default=list)
    album: Mapped[str | None]
    duration_ms: Mapped[int | None]
    isrc: Mapped[str | None]
    source_metadata: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSON, default=dict
    )


class Playlist(Base):
    __tablename__ = "playlists"
    __table_args__ = (
        UniqueConstraint(
            "migration_id", "source_playlist_id", name="uq_playlists_source"
        ),
        UniqueConstraint(
            "migration_id", "target_playlist_id", name="uq_playlists_target"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    migration_id: Mapped[int] = mapped_column(ForeignKey("migrations.id"))
    source_playlist_id: Mapped[str | None]
    target_playlist_id: Mapped[str | None]
    name: Mapped[str]
    description: Mapped[str | None]
    status: Mapped[str]


Index(
    "uq_playlists_liked_copy",
    Playlist.migration_id,
    unique=True,
    sqlite_where=Playlist.source_playlist_id.is_(None),
)


class PlaylistItem(Base):
    __tablename__ = "playlist_items"
    __table_args__ = (
        UniqueConstraint("playlist_id", "position", name="uq_playlist_items_position"),
        CheckConstraint("position >= 0", name="ck_playlist_items_position"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    playlist_id: Mapped[int] = mapped_column(ForeignKey("playlists.id"))
    track_id: Mapped[int] = mapped_column(ForeignKey("tracks.id"))
    position: Mapped[int]
    added_at: Mapped[datetime | None]


class Match(Base):
    __tablename__ = "matches"
    __table_args__ = (
        UniqueConstraint("migration_id", "track_id", name="uq_matches_track"),
        UniqueConstraint("migration_id", "id", name="uq_matches_migration_id"),
        CheckConstraint("confidence BETWEEN 0 AND 100", name="ck_matches_confidence"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    migration_id: Mapped[int] = mapped_column(ForeignKey("migrations.id"))
    track_id: Mapped[int] = mapped_column(ForeignKey("tracks.id"))
    status: Mapped[str]
    target_track_id: Mapped[str | None]
    confidence: Mapped[float | None]
    candidates: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    manually_selected: Mapped[bool] = mapped_column(default=False)
    error_message: Mapped[str | None]


class ImportItem(Base):
    __tablename__ = "import_items"
    __table_args__ = (
        ForeignKeyConstraint(
            ["migration_id", "match_id"], ["matches.migration_id", "matches.id"]
        ),
        ForeignKeyConstraint(
            ["migration_id", "target_playlist_id"],
            ["playlists.migration_id", "playlists.target_playlist_id"],
        ),
        UniqueConstraint(
            "migration_id",
            "target_playlist_id",
            "source_position",
            name="uq_import_items_position",
        ),
        CheckConstraint(
            "(target_playlist_id IS NULL AND source_position IS NULL) OR "
            "(target_playlist_id IS NOT NULL AND source_position IS NOT NULL "
            "AND source_position >= 0)",
            name="ck_import_items_destination",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    migration_id: Mapped[int] = mapped_column(ForeignKey("migrations.id"))
    match_id: Mapped[int]
    target_playlist_id: Mapped[str | None]
    source_position: Mapped[int | None]
    status: Mapped[str]
    imported_at: Mapped[datetime | None]
    error_message: Mapped[str | None]


Index(
    "uq_import_items_liked_match",
    ImportItem.migration_id,
    ImportItem.match_id,
    unique=True,
    sqlite_where=ImportItem.target_playlist_id.is_(None),
)
