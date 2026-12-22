from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    CheckConstraint,
    Computed,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    UniqueConstraint,
    func,
    text,
    true,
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


WAITING_PLAYLIST_RESOLUTION = "WAITING_PLAYLIST_RESOLUTION"


ACTIVE_MIGRATION_STATES = (
    "FETCHING",
    "MATCHING",
    "IMPORTING",
    "PAUSED",
    "WAITING_RATE_LIMIT",
    "WAITING_QUOTA",
    WAITING_PLAYLIST_RESOLUTION,
)
ACTIVE_SLOT_SQL = (
    f"CASE WHEN status IN ({', '.join(map(repr, ACTIVE_MIGRATION_STATES))}) THEN 1 END"
)


class Migration(Base):
    __tablename__ = "migrations"
    __table_args__ = (Index("uq_migrations_active", "active_slot", unique=True),)

    id: Mapped[int] = mapped_column(primary_key=True)
    source_connection_id: Mapped[int] = mapped_column(ForeignKey("connections.id"))
    target_connection_id: Mapped[int] = mapped_column(ForeignKey("connections.id"))
    status: Mapped[str]
    phase: Mapped[str] = mapped_column(server_default=text("'MATCHING'"))
    active_slot: Mapped[int | None] = mapped_column(
        Computed(ACTIVE_SLOT_SQL, persisted=False)
    )
    resume_at: Mapped[float | None]
    rate_limit_retried: Mapped[bool] = mapped_column(server_default=text("0"))
    current_track_id: Mapped[int | None]
    options: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    explicit_review: Mapped[dict | None] = mapped_column(
        JSON(none_as_null=True), deferred=True
    )
    like_sync: Mapped[dict | None] = mapped_column(
        JSON(none_as_null=True), deferred=True
    )
    confirmed_import: Mapped[dict[str, Any] | None] = mapped_column(
        JSON(none_as_null=True), deferred=True
    )
    error_message: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(
        server_default=func.current_timestamp()
    )
    updated_at: Mapped[datetime] = mapped_column(
        server_default=func.current_timestamp(), onupdate=func.current_timestamp()
    )
    completed_at: Mapped[datetime | None]

    @property
    def quota_auto_resume(self) -> bool:
        return self.options.get("quota_auto_resume") is True

    @property
    def auto_resume_pending(self) -> bool:
        # Share the retry budget until the current track/batch makes progress.
        return (
            self.resume_at is not None
            and not self.rate_limit_retried
            and (
                self.status == "WAITING_RATE_LIMIT"
                or (self.status == "WAITING_QUOTA" and self.quota_auto_resume)
            )
        )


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
    creation_status: Mapped[str | None]
    creation_attempted_at: Mapped[datetime | None]
    creation_error: Mapped[str | None]
    fill_snapshot_id: Mapped[str | None]
    order_draft: Mapped[dict | None] = mapped_column(
        JSON(none_as_null=True), deferred=True
    )
    filled_at: Mapped[datetime | None]
    name: Mapped[str]
    description: Mapped[str | None]
    status: Mapped[str]
    source_count: Mapped[int | None]
    source_entries: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSON(none_as_null=True), deferred=True
    )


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
        Index(
            "ix_playlist_items_track_available", "track_id", "available", "playlist_id"
        ),
        CheckConstraint("position >= 0", name="ck_playlist_items_position"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    playlist_id: Mapped[int] = mapped_column(ForeignKey("playlists.id"))
    track_id: Mapped[int | None] = mapped_column(ForeignKey("tracks.id"))
    source_album_id: Mapped[str | None]
    source_track_available: Mapped[bool | None]
    available: Mapped[bool] = mapped_column(server_default=true())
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
    reasons: Mapped[list[str]] = mapped_column(
        JSON, default=list, server_default=text("'[]'")
    )
    decision_version: Mapped[int] = mapped_column(server_default=text("0"))
    pending_spotify_id: Mapped[str | None]
    search_attempts: Mapped[int] = mapped_column(server_default=text("0"))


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
        CheckConstraint(
            "(target_playlist_id IS NULL AND source_position IS NULL) OR "
            "(target_playlist_id IS NOT NULL AND source_position IS NOT NULL "
            "AND source_position >= 0)",
            name="ck_import_items_destination",
        ),
        UniqueConstraint(
            "migration_id",
            "target_playlist_id",
            "source_position",
            name="uq_import_items_position",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    migration_id: Mapped[int] = mapped_column(ForeignKey("migrations.id"))
    match_id: Mapped[int]
    target_playlist_id: Mapped[str | None]
    source_position: Mapped[int | None]
    target_position: Mapped[int | None]
    status: Mapped[str]
    imported_at: Mapped[datetime | None]
    error_message: Mapped[str | None]
    track_uri: Mapped[str | None]
    batch_index: Mapped[int | None]
    initially_saved: Mapped[bool | None]
    save_attempts: Mapped[int] = mapped_column(server_default=text("0"))


Index(
    "uq_import_items_liked_match",
    ImportItem.migration_id,
    ImportItem.match_id,
    unique=True,
    sqlite_where=ImportItem.target_playlist_id.is_(None),
)
Index(
    "uq_import_items_liked_uri",
    ImportItem.migration_id,
    ImportItem.track_uri,
    unique=True,
    sqlite_where=ImportItem.target_playlist_id.is_(None),
)
Index("ix_import_items_batch", ImportItem.migration_id, ImportItem.batch_index)


Index(
    "uq_import_items_target_position",
    ImportItem.migration_id,
    ImportItem.target_playlist_id,
    ImportItem.target_position,
    unique=True,
    sqlite_where=ImportItem.target_position.is_not(None),
)


class SpotifyUsage(Base):
    """One aggregate per search track, or one per non-search operation."""

    __tablename__ = "spotify_usage"
    migration_id: Mapped[int] = mapped_column(
        ForeignKey("migrations.id", ondelete="CASCADE"), primary_key=True
    )
    pass_number: Mapped[int] = mapped_column(primary_key=True)
    operation: Mapped[str] = mapped_column(primary_key=True)
    # Zero groups operations which do not have a single source track.
    track_key: Mapped[int] = mapped_column(primary_key=True)
    attempts: Mapped[int] = mapped_column(server_default="0")
    retries: Mapped[int] = mapped_column(server_default="0")
    after_refresh: Mapped[int] = mapped_column(server_default="0")
    rate_limited: Mapped[int] = mapped_column(server_default="0")
    quota_exceeded: Mapped[int] = mapped_column(server_default="0")
    cache_hits: Mapped[int] = mapped_column(server_default="0")


class SearchQueue(Base):
    __tablename__ = "search_queue"

    migration_id: Mapped[int] = mapped_column(
        ForeignKey("migrations.id", ondelete="CASCADE"), primary_key=True
    )
    track_id: Mapped[int] = mapped_column(ForeignKey("tracks.id"), primary_key=True)
    pass_number: Mapped[int]
    attempts: Mapped[int]
    cursor: Mapped[dict[str, Any]] = mapped_column(JSON)
    last_error: Mapped[str | None]


class MatchCache(Base):
    __tablename__ = "match_cache"

    source_connection_id: Mapped[int] = mapped_column(
        ForeignKey("connections.id", ondelete="CASCADE"), primary_key=True
    )
    target_connection_id: Mapped[int] = mapped_column(
        ForeignKey("connections.id", ondelete="CASCADE"), primary_key=True
    )
    source_provider: Mapped[str] = mapped_column(primary_key=True)
    source_id: Mapped[str] = mapped_column(primary_key=True)
    target_provider: Mapped[str] = mapped_column(primary_key=True)
    market: Mapped[str] = mapped_column(primary_key=True)
    source_signature: Mapped[str]
    algorithm: Mapped[str]
    manual: Mapped[bool]
    candidates: Mapped[list[dict[str, Any]]] = mapped_column(JSON)
    checked_at: Mapped[datetime]


class ImportPortion(Base):
    __tablename__ = "import_portions"
    __table_args__ = (UniqueConstraint("migration_id", "preview_token"),)

    migration_id: Mapped[int] = mapped_column(
        ForeignKey("migrations.id", ondelete="CASCADE"), primary_key=True
    )
    revision: Mapped[int] = mapped_column(primary_key=True)
    preview_token: Mapped[str]
    snapshot: Mapped[dict] = mapped_column(JSON)
    checkpoint: Mapped[dict] = mapped_column(JSON)
    insertions: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    status: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(
        server_default=func.current_timestamp()
    )
