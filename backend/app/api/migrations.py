from datetime import UTC, datetime
from typing import Annotated, Self

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from app.api.connections import active_connection
from app.api.errors import ApiError
from app.database.models import Match, Migration, Playlist, PlaylistItem, Track
from app.providers import spotify, yandex
from app.services.matching import match_summary, pending_count
from app.services.migration_worker import Action

router = APIRouter(prefix="/api/migrations", tags=["migrations"])


class SourceSelection(BaseModel):
    source_connection_id: int = Field(gt=0)
    target_connection_id: int = Field(gt=0)
    include_likes: bool = False
    all_playlists: bool = False
    playlist_ids: list[Annotated[str, Field(pattern=r"^[0-9]+$")]] = Field(
        default_factory=list
    )

    @model_validator(mode="after")
    def validate_selection(self) -> Self:
        if self.all_playlists and self.playlist_ids:
            raise ValueError("Choose all playlists or specify playlist IDs")
        if not (self.include_likes or self.all_playlists or self.playlist_ids):
            raise ValueError("Select at least one collection")
        self.playlist_ids = list(dict.fromkeys(self.playlist_ids))
        return self


def _snapshot(session: Session, migration: Migration) -> dict[str, object]:
    position_count = func.count(PlaylistItem.id)
    collections = session.execute(
        select(Playlist, position_count)
        .outerjoin(PlaylistItem, PlaylistItem.playlist_id == Playlist.id)
        .where(Playlist.migration_id == migration.id)
        .group_by(Playlist.id)
        .order_by(Playlist.id)
    )
    counts = dict(
        session.execute(
            select(Match.status, func.count())
            .where(Match.migration_id == migration.id)
            .group_by(Match.status)
        ).all()
    )
    return {
        "id": migration.id,
        "status": migration.status,
        "options": migration.options,
        "phase": migration.phase,
        "error": migration.error_message,
        "resume_at": datetime.fromtimestamp(migration.resume_at, UTC)
        if migration.resume_at is not None
        else None,
        "current_track_id": migration.current_track_id,
        "counts": counts,
        "remaining": pending_count(session, migration.id)
        if migration.phase == "MATCHING"
        else None,
        "collections": [
            {
                "id": playlist.id,
                "source_collection_id": playlist.source_playlist_id,
                "name": playlist.name,
                "description": playlist.description,
                "track_count": count,
                "source_count": playlist.source_count
                if playlist.source_count is not None
                else (count if playlist.status == "FETCHED" else None),
                "status": playlist.status,
            }
            for playlist, count in collections
        ],
    }


@router.post("", status_code=201)
def create_migration(choice: SourceSelection, request: Request) -> dict[str, object]:
    worker = request.app.state.migration_worker
    if not worker.available:
        raise ApiError(503, "migration_schema_unavailable")
    with worker.write() as session:
        source = active_connection(session, choice.source_connection_id)
        target = active_connection(session, choice.target_connection_id)
        if source.provider != yandex.PROVIDER or target.provider != spotify.PROVIDER:
            raise ApiError(400, "migration_provider_pair_required")
        migration = Migration(
            source_connection_id=choice.source_connection_id,
            target_connection_id=choice.target_connection_id,
            status="CREATED",
            phase="FETCHING",
            options=choice.model_dump(
                exclude={"source_connection_id", "target_connection_id"}
            ),
        )
        session.add(migration)
        session.flush()
        return _snapshot(session, migration)


@router.get("/{migration_id}")
def get_migration(migration_id: int, request: Request) -> dict[str, object]:
    with Session(request.app.state.database_engine) as session:
        migration = session.get(Migration, migration_id)
        if migration is None:
            raise ApiError(404, "migration_not_found")
        return _snapshot(session, migration)


def _command(migration_id: int, action: Action, request: Request) -> dict[str, object]:
    request.app.state.migration_worker.command(migration_id, action)
    return get_migration(migration_id, request)


@router.post("/{migration_id}/start", status_code=202)
def start_migration(migration_id: int, request: Request) -> dict[str, object]:
    return _command(migration_id, "start", request)


@router.post("/{migration_id}/pause")
def pause_migration(migration_id: int, request: Request) -> dict[str, object]:
    return _command(migration_id, "pause", request)


@router.post("/{migration_id}/resume", status_code=202)
def resume_migration(migration_id: int, request: Request) -> dict[str, object]:
    return _command(migration_id, "resume", request)


@router.post("/{migration_id}/cancel")
def cancel_migration(migration_id: int, request: Request) -> dict[str, object]:
    return _command(migration_id, "cancel", request)


@router.post("/{migration_id}/retry", status_code=202)
def retry_migration(migration_id: int, request: Request) -> dict[str, object]:
    return _command(migration_id, "retry", request)


@router.get("/{migration_id}/tracks")
def get_positions(
    migration_id: int,
    request: Request,
    playlist_id: Annotated[int, Query(gt=0)],
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> dict[str, object]:
    with Session(request.app.state.database_engine) as session:
        playlist = session.get(Playlist, playlist_id)
        if playlist is None or playlist.migration_id != migration_id:
            raise ApiError(404, "migration_collection_not_found")
        positions = session.execute(
            select(PlaylistItem, Track, Match)
            .outerjoin(Track, Track.id == PlaylistItem.track_id)
            .outerjoin(
                Match,
                and_(
                    Match.migration_id == migration_id,
                    Match.track_id == PlaylistItem.track_id,
                ),
            )
            .where(PlaylistItem.playlist_id == playlist_id)
            .order_by(PlaylistItem.position)
            .offset(offset)
            .limit(limit)
        )
        return {
            "offset": offset,
            "limit": limit,
            "items": [
                {
                    "position": position.position,
                    "added_at": position.added_at,
                    "available": position.available,
                    "source_album_id": position.source_album_id,
                    "match": match_summary(match) if match else None,
                    "track": {
                        "id": track.id,
                        "source_id": track.source_id,
                        "title": track.title,
                        "artists": track.artists,
                        "album": track.album,
                        "duration_ms": track.duration_ms,
                        "isrc": track.isrc,
                        **track.source_metadata,
                    }
                    if track
                    else None,
                }
                for position, track, match in positions
            ],
        }
