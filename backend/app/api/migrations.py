from typing import Annotated, Self

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from app.api.connections import active_connection
from app.api.errors import ApiError
from app.api.spotify_auth import spotify_read_session
from app.database.models import Match, Migration, Playlist, PlaylistItem, Track
from app.database.queries import read_credentials
from app.providers import spotify, yandex
from app.services.matching import match_summary, pending_count, run_matching
from app.services.source_snapshot import store_collections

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


def _select_collections(
    token: str, user_id: str, choice: SourceSelection
) -> list[yandex.Collection]:
    selected = []
    if choice.include_likes:
        selected.append(
            yandex.Collection("liked_tracks", "liked_tracks", "Мне нравится")
        )
    if not (choice.all_playlists or choice.playlist_ids):
        return selected

    playlists = {
        collection.id: collection
        for collection in yandex.get_collections(token, user_id)
        if collection.kind == "playlist"
    }
    if choice.all_playlists:
        selected.extend(playlists.values())
    else:
        for playlist_id in choice.playlist_ids:
            if playlist_id not in playlists:
                raise ApiError(404, "yandex_playlist_not_found")
            selected.append(playlists[playlist_id])
    return selected


def _snapshot(session: Session, migration: Migration) -> dict[str, object]:
    position_count = func.count(PlaylistItem.id)
    collections = session.execute(
        select(Playlist, position_count)
        .outerjoin(PlaylistItem, PlaylistItem.playlist_id == Playlist.id)
        .where(Playlist.migration_id == migration.id)
        .group_by(Playlist.id)
        .order_by(Playlist.id)
    )
    return {
        "id": migration.id,
        "status": migration.status,
        "options": migration.options,
        "collections": [
            {
                "id": playlist.id,
                "source_collection_id": playlist.source_playlist_id,
                "name": playlist.name,
                "description": playlist.description,
                "track_count": count,
            }
            for playlist, count in collections
        ],
    }


@router.post("", status_code=201)
def create_migration(choice: SourceSelection, request: Request) -> dict[str, object]:
    engine = request.app.state.database_engine
    with Session(engine) as session:
        source = active_connection(session, choice.source_connection_id)
        target = active_connection(session, choice.target_connection_id)
        if source.provider != yandex.PROVIDER or target.provider != spotify.PROVIDER:
            raise ApiError(400, "migration_provider_pair_required")
        token, user_id = read_credentials(source).decode(), source.external_user_id

    selected = _select_collections(token, user_id, choice)
    if not selected:
        raise ApiError(404, "yandex_collections_not_found")

    try:
        with Session(engine) as session, session.begin():
            active_connection(session, choice.source_connection_id)
            active_connection(session, choice.target_connection_id)
            migration = Migration(
                source_connection_id=choice.source_connection_id,
                target_connection_id=choice.target_connection_id,
                status="CREATED",
                options={
                    "include_likes": choice.include_likes,
                    "all_playlists": choice.all_playlists,
                    "playlist_ids": [
                        collection.id
                        for collection in selected
                        if collection.kind == "playlist"
                    ],
                },
            )
            session.add(migration)
            session.flush()
            store_collections(session, migration, token, user_id, selected)
            return _snapshot(session, migration)
    except yandex.IncompleteCollectionError:
        raise ApiError(502, "yandex_incomplete_collection") from None


@router.get("/{migration_id}")
def get_migration(migration_id: int, request: Request) -> dict[str, object]:
    with Session(request.app.state.database_engine) as session:
        migration = session.get(Migration, migration_id)
        if migration is None:
            raise ApiError(404, "migration_not_found")
        return _snapshot(session, migration)


@router.post("/{migration_id}/start")
def start_matching(
    migration_id: int, request: Request, response: Response
) -> dict[str, object]:
    """Search the stored snapshot and reuse transactionally saved results."""
    engine = request.app.state.database_engine
    with Session(engine) as session:
        migration = session.get(Migration, migration_id)
        if migration is None:
            raise ApiError(404, "migration_not_found")
        target_id = migration.target_connection_id
        remaining = pending_count(session, migration_id)

    error = None
    if remaining:
        settings = request.app.state.settings
        with spotify_read_session(target_id, request) as reader:
            error = run_matching(
                engine,
                reader,
                migration_id,
                max_attempts=settings.match_max_search_attempts,
                thresholds=settings.match_thresholds,
            )
    if error is not None and error.retry_after is not None:
        response.headers["Retry-After"] = str(error.retry_after)

    with Session(engine) as session:
        counts = dict(
            session.execute(
                select(Match.status, func.count())
                .where(Match.migration_id == migration_id)
                .group_by(Match.status)
            ).all()
        )
        return {
            "migration_id": migration_id,
            "counts": counts,
            "remaining": pending_count(session, migration_id),
            "stopped": error.code if error is not None else None,
        }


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
