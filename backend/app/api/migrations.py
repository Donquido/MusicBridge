from datetime import UTC, datetime
from typing import Annotated, Literal, Self

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator
from sqlalchemy import Select, and_, func, select
from sqlalchemy.orm import Session

from app.api.connections import active_connection
from app.api.errors import ApiError
from app.api.spotify_auth import spotify_read_session
from app.database.models import (
    WAITING_PLAYLIST_RESOLUTION,
    ImportItem,
    ImportPortion,
    Match,
    Migration,
    Playlist,
    PlaylistItem,
    Track,
)
from app.logging_config import logger
from app.matching.scorer import MatchStatus
from app.providers import spotify, yandex
from app.services import like_sync, playlist_order, staged_import
from app.services.import_plan import (
    ConfirmedImport,
    OrderFilter,
    OrderView,
    affected_positions,
    build_import_plan,
    order_page,
    preview_token,
    source_playlists,
    summarize_import,
)
from app.services.liked_import import liked_items_for, queue_liked_import
from app.services.matching import match_summary, pending_count, track_summary
from app.services.migration_progress import migration_progress
from app.services.migration_worker import Action
from app.services.playlist_creation import (
    SKIPPED,
    UNCERTAIN,
    bind_created_playlist,
    queue_playlist_creation,
)
from app.services.playlist_filling import playlist_items_for, queue_playlist_filling
from app.services.review import local_review
from app.services.spotify_usage import meter_spotify

router = APIRouter(prefix="/api/migrations", tags=["migrations"])


class SourceSelection(BaseModel):
    source_connection_id: int = Field(gt=0)
    target_connection_id: int = Field(gt=0)
    quota_auto_resume: StrictBool = False
    defer_extended: StrictBool = False
    market: str = Field(default="", pattern=r"^([A-Z]{2})?$")
    include_likes: bool = False
    restore_removed_likes: StrictBool = False
    reuse_likes_playlist_id: int | None = Field(default=None, gt=0)
    copy_likes_to_playlist: bool = False
    all_playlists: bool = False
    playlist_ids: list[Annotated[str, Field(pattern=r"^[0-9]+$")]] = Field(
        default_factory=list
    )

    @model_validator(mode="after")
    def validate_selection(self) -> Self:
        if self.reuse_likes_playlist_id and not self.copy_likes_to_playlist:
            raise ValueError("Select private copy before reusing a playlist")
        if self.restore_removed_likes and not self.include_likes:
            raise ValueError("Select liked tracks before restoring")
        if self.copy_likes_to_playlist and not self.include_likes:
            raise ValueError("Select liked tracks before requesting a playlist copy")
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
                "target_playlist_id": playlist.target_playlist_id,
                "target_playlist_url": (
                    f"https://open.spotify.com/playlist/{playlist.target_playlist_id}"
                    if playlist.target_playlist_id
                    else None
                ),
                "creation_status": playlist.creation_status,
                "creation_attempted_at": (
                    playlist.creation_attempted_at.replace(tzinfo=UTC)
                    if playlist.creation_attempted_at
                    else None
                ),
                "creation_error": playlist.creation_error,
                "filled_at": playlist.filled_at.replace(tzinfo=UTC)
                if playlist.filled_at
                else None,
                "track_count": count,
                "source_count": playlist.source_count
                if playlist.source_count is not None
                else (count if playlist.status == "FETCHED" else None),
                "status": playlist.status,
            }
            for playlist, count in collections
        ],
    }


@router.get("/like-copies")
def like_copies(source: int, target: int, request: Request) -> list[dict]:
    with Session(request.app.state.database_engine) as session:
        active_connection(session, source)
        active_connection(session, target)
        return like_sync.copies(session, source, target)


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
        if choice.reuse_likes_playlist_id:
            like_sync.selected_copy(
                session, source.id, target.id, choice.reuse_likes_playlist_id
            )
        migration = Migration(
            source_connection_id=choice.source_connection_id,
            target_connection_id=choice.target_connection_id,
            status="CREATED",
            phase="FETCHING",
            options={
                "two_pass": True,
                **choice.model_dump(
                    exclude={"source_connection_id", "target_connection_id"}
                ),
            },
        )
        session.add(migration)
        session.flush()
        result = _snapshot(session, migration)
    logger.info(
        "migration_created",
        extra={
            "migration_id": result["id"],
            "phase": result["phase"],
            "status": result["status"],
        },
    )
    return result


@router.get("/{migration_id}")
def get_migration(migration_id: int, request: Request) -> dict[str, object]:
    with Session(request.app.state.database_engine) as session:
        migration = session.get(Migration, migration_id)
        if migration is None:
            raise ApiError(404, "migration_not_found")
        return _snapshot(session, migration)


@router.get("/{migration_id}/progress")
def get_migration_progress(
    migration_id: int, request: Request, response: Response
) -> dict[str, object]:
    with Session(request.app.state.database_engine) as session:
        migration = session.get(Migration, migration_id)
        if migration is None:
            raise ApiError(404, "migration_not_found")
        if not request.app.state.migration_worker.available:
            raise ApiError(503, "migration_schema_unavailable")
        response.headers["Cache-Control"] = "no-store"
        result = migration_progress(session, migration)
        if request.app.state.settings.staged_import_enabled:
            result["staged_enabled"] = True
        if migration.options.get("like_summary"):
            result["like_summary"] = migration.options["like_summary"]
        if migration.options.get("staged_revision"):
            revision = migration.options["staged_revision"]
            result["staged_revision"] = revision
            if migration.error_message == "spotify_playlist_content_conflict":
                portion = session.get_one(ImportPortion, (migration.id, revision))
                for state in (portion.insertions or {}).values():
                    if state.get("conflict"):
                        diff = state["conflict"]
                        playlist = session.get_one(Playlist, diff["playlist_id"])
                        result["playlist_conflict"] = {
                            **diff,
                            "name": playlist.name,
                            "target_id": playlist.target_playlist_id,
                        }
                        break
        elif (
            migration.error_message == "spotify_playlist_content_conflict"
            and migration.like_sync
        ):
            diff = migration.like_sync.get("insertion", {}).get("conflict")
            if diff:
                playlist = session.get_one(Playlist, diff["playlist_id"])
                result["playlist_conflict"] = {
                    **diff,
                    "name": playlist.name,
                    "target_id": playlist.target_playlist_id,
                }
        return result


class TwoPassPreference(BaseModel):
    defer_extended: StrictBool


@router.post("/{migration_id}/two-pass")
def enable_two_pass(
    migration_id: int, preference: TwoPassPreference, request: Request
) -> dict[str, object]:
    request.app.state.migration_worker.enable_two_pass(
        migration_id, preference.defer_extended
    )
    return get_migration(migration_id, request)


class QuotaPreference(BaseModel):
    enabled: StrictBool


@router.post("/{migration_id}/quota-auto-resume")
def set_quota_auto_resume(
    migration_id: int, preference: QuotaPreference, request: Request
) -> dict[str, object]:
    worker = request.app.state.migration_worker
    if not worker.available:
        raise ApiError(503, "migration_schema_unavailable")
    with worker.write() as session:
        migration = session.get(Migration, migration_id)
        if migration is None:
            raise ApiError(404, "migration_not_found")
        if migration.status in ("CANCELLED", "COMPLETED", "COMPLETED_WITH_ERRORS"):
            raise ApiError(409, "migration_invalid_transition")
        migration.options = {
            **migration.options,
            "quota_auto_resume": preference.enabled,
        }
        result = {
            "quota_auto_resume": preference.enabled,
            "auto_resume_pending": migration.auto_resume_pending,
        }
    worker.wake()
    return result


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


class ImportConfirmation(BaseModel):
    staged: StrictBool = False
    preview_token: str = Field(pattern=r"^[a-f0-9]{64}$")
    copy_likes_to_playlist: bool | None = None


def _import_migration(session: Session, migration_id: int) -> Migration:
    migration = session.get(Migration, migration_id)
    if migration is None:
        raise ApiError(404, "migration_not_found")
    return migration


def _copy_likes(migration: Migration, requested: bool | None) -> bool:
    return (
        requested
        if requested is not None
        else bool(migration.options.get("copy_likes_to_playlist", False))
    )


@router.get("/{migration_id}/preview")
def preview_import(
    migration_id: int,
    request: Request,
    copy_likes_to_playlist: bool | None = None,
    staged: bool = False,
) -> dict[str, object]:
    if not request.app.state.migration_worker.available:
        raise ApiError(503, "migration_schema_unavailable")
    with Session(request.app.state.database_engine) as session:
        migration = _import_migration(session, migration_id)
        if staged:
            if not request.app.state.settings.staged_import_enabled:
                raise ApiError(409, "staged_import_disabled")
            plan, connected = staged_import.draft(
                session, migration, _copy_likes(migration, copy_likes_to_playlist)
            )
            return staged_import.summary(plan, migration.status, connected=connected)
        if migration.options.get("staged_revision"):
            raise ApiError(409, "import_already_confirmed")
        if migration.confirmed_import is not None:
            saved = ConfirmedImport.model_validate(migration.confirmed_import)
            return summarize_import(
                saved.plan, saved.preview_token, status=migration.status, confirmed=True
            )
        if migration.status != "AWAITING_REVIEW":
            raise ApiError(409, "migration_invalid_transition")
        plan, connected = build_import_plan(
            session,
            migration,
            copy_likes_to_playlist=_copy_likes(migration, copy_likes_to_playlist),
        )
        return summarize_import(
            plan,
            preview_token(plan),
            status=migration.status,
            confirmed=False,
            connected=connected,
        )


def _confirm_plan(
    session: Session, migration: Migration, confirmation: ImportConfirmation
) -> ConfirmedImport:
    if migration.confirmed_import is not None and migration.status != "CANCELLED":
        saved = ConfirmedImport.model_validate(migration.confirmed_import)
        if confirmation.preview_token != saved.preview_token or (
            confirmation.copy_likes_to_playlist is not None
            and confirmation.copy_likes_to_playlist != saved.plan.copy_likes_to_playlist
        ):
            raise ApiError(409, "import_already_confirmed")
        return saved
    if migration.status != "AWAITING_REVIEW":
        raise ApiError(409, "migration_invalid_transition")
    plan, connected = build_import_plan(
        session,
        migration,
        copy_likes_to_playlist=_copy_likes(
            migration, confirmation.copy_likes_to_playlist
        ),
    )
    token = preview_token(plan)
    if token != confirmation.preview_token:
        raise ApiError(409, "import_preview_changed")
    draft = summarize_import(
        plan, token, status=migration.status, confirmed=False, connected=connected
    )
    if not draft["can_confirm"]:
        raise ApiError(409, "import_plan_blocked")
    saved = ConfirmedImport(preview_token=token, plan=plan)
    like_sync.bind_copy(session, migration, plan)
    migration.confirmed_import = saved.model_dump(mode="json")
    migration.status = "READY"
    return saved


@router.post("/{migration_id}/import")
def confirm_import(
    migration_id: int, confirmation: ImportConfirmation, request: Request
) -> dict[str, object]:
    worker = request.app.state.migration_worker
    if not worker.available:
        raise ApiError(503, "migration_schema_unavailable")
    with worker.write() as session:
        migration = _import_migration(session, migration_id)
        if confirmation.staged:
            if not request.app.state.settings.staged_import_enabled:
                raise ApiError(409, "staged_import_disabled")
            result, queued = staged_import.confirm(
                session,
                migration,
                _copy_likes(migration, confirmation.copy_likes_to_playlist),
                confirmation.preview_token,
                busy=worker.executing,
            )
        else:
            if migration.options.get("staged_revision"):
                raise ApiError(409, "import_already_confirmed")
            saved = _confirm_plan(session, migration, confirmation)
            queued = migration.status == "READY" and (
                queue_liked_import(session, migration, saved.plan)
                or queue_playlist_creation(session, migration, saved.plan)
                or queue_playlist_filling(session, migration, saved.plan)
            )
            result = summarize_import(
                saved.plan, saved.preview_token, status=migration.status, confirmed=True
            )
    if queued:
        logger.info(
            "migration_status_changed",
            extra={
                "migration_id": migration_id,
                "phase": "IMPORTING",
                "status": "IMPORTING",
            },
        )
        worker.wake()
    return result


class ConfirmCreatedPlaylist(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["confirm"]
    target_playlist_id: str = Field(pattern=spotify.PLAYLIST_ID_PATTERN)
    created_by_attempt: Literal[True]


class SkipPlaylistCreation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["skip"]


def _unresolved_playlist(
    session: Session, migration_id: int, playlist_id: int
) -> tuple[Migration, Playlist, ConfirmedImport]:
    migration = _import_migration(session, migration_id)
    row = session.get(Playlist, playlist_id)
    if row is None or row.migration_id != migration_id:
        raise ApiError(404, "migration_collection_not_found")
    if (
        migration.status != WAITING_PLAYLIST_RESOLUTION
        or row.creation_status != UNCERTAIN
        or migration.confirmed_import is None
    ):
        raise ApiError(409, "playlist_creation_not_waiting")
    saved = ConfirmedImport.model_validate(migration.confirmed_import)
    if saved.plan.target_connection_id != migration.target_connection_id or not any(
        collection.playlist_id == row.id
        and any(
            destination.kind == "private_playlist"
            for destination in collection.destinations
        )
        for collection in saved.plan.collections
    ):
        raise ApiError(409, "playlist_creation_plan_invalid")
    return migration, row, saved


@router.post("/{migration_id}/playlists/{playlist_id}/resolve")
def resolve_playlist_creation(
    migration_id: int,
    playlist_id: int,
    resolution: Annotated[
        ConfirmCreatedPlaylist | SkipPlaylistCreation, Field(discriminator="action")
    ],
    request: Request,
) -> dict[str, object]:
    worker = request.app.state.migration_worker
    if not worker.available:
        raise ApiError(503, "migration_schema_unavailable")

    if isinstance(resolution, ConfirmCreatedPlaylist):
        with Session(request.app.state.database_engine) as session:
            _, _, saved = _unresolved_playlist(session, migration_id, playlist_id)
        with (
            meter_spotify(request.app.state.database_engine, migration_id),
            spotify_read_session(saved.plan.target_connection_id, request) as reader,
        ):
            if reader.account_id != saved.plan.target_account_id:
                raise spotify.ReauthorizationRequired
            reader.verify_private_playlist(resolution.target_playlist_id)

    with worker.write() as session:
        migration, row, saved = _unresolved_playlist(session, migration_id, playlist_id)
        if isinstance(resolution, ConfirmCreatedPlaylist):
            connection = active_connection(session, saved.plan.target_connection_id)
            if (
                connection.provider != spotify.PROVIDER
                or connection.external_user_id != saved.plan.target_account_id
            ):
                raise spotify.ReauthorizationRequired
            bind_created_playlist(session, row, resolution.target_playlist_id)
        else:
            row.creation_status = SKIPPED
        migration.status = "IMPORTING"
        migration.error_message = None
        result = _snapshot(session, migration)
    worker.wake()
    return result


@router.get("/{migration_id}/import/items")
def import_items(
    migration_id: int,
    request: Request,
    playlist_id: Annotated[int | None, Query(gt=0)] = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> dict[str, object]:
    if not request.app.state.migration_worker.available:
        raise ApiError(503, "migration_schema_unavailable")
    with Session(request.app.state.database_engine) as session:
        migration = _import_migration(session, migration_id)
        if playlist_id is None:
            criteria = liked_items_for(migration_id)
            order = ImportItem.id
            destination = "liked_songs"
        else:
            playlist = session.get(Playlist, playlist_id)
            if playlist is None or playlist.migration_id != migration_id:
                raise ApiError(404, "migration_collection_not_found")
            criteria = playlist_items_for(migration_id, playlist.target_playlist_id)
            order = ImportItem.target_position.nulls_last()
            destination = "private_playlist"
        counts = dict(
            session.execute(
                select(ImportItem.status, func.count())
                .where(*criteria)
                .group_by(ImportItem.status)
            ).all()
        )
        items = session.scalars(
            select(ImportItem)
            .where(*criteria)
            .order_by(order)
            .offset(offset)
            .limit(limit)
        )
        return {
            "migration_id": migration_id,
            "status": migration.status,
            "total": sum(counts.values()),
            "counts": counts,
            "offset": offset,
            "limit": limit,
            "items": [
                {
                    "match_id": item.match_id,
                    "destination": destination,
                    "source_position": item.source_position,
                    "target_position": item.target_position,
                    "uri": item.track_uri,
                    "batch_index": item.batch_index,
                    "initially_saved": item.initially_saved,
                    "save_attempts": item.save_attempts,
                    "status": item.status,
                    "imported_at": item.imported_at.replace(tzinfo=UTC)
                    if item.imported_at
                    else None,
                    "error": item.error_message,
                }
                for item in items
            ],
        }


REVIEW_STATUSES = (
    MatchStatus.REVIEW_REQUIRED,
    MatchStatus.NOT_FOUND,
    MatchStatus.UNAVAILABLE,
    MatchStatus.ERROR,
    "PENDING",
)
TrackFilter = MatchStatus | Literal["all", "attention", "SKIPPED", "PENDING"]
TrackOrder = Literal["source", "score_asc", "score_desc"]


def _filter_tracks(rows: Select, status: TrackFilter, query: str | None) -> Select:
    if status == "attention":
        rows = rows.where(Match.status.in_(REVIEW_STATUSES))
    elif status == "PENDING":
        rows = rows.where(Match.id.is_(None) | (Match.status == "PENDING"))
    elif status != "all":
        rows = rows.where(Match.status == status)
    if query and (needle := query.strip().casefold()):
        artists = func.json_each(Track.artists).table_valued("value")
        artist_hit = (
            select(1)
            .select_from(artists)
            .where(func.instr(func.casefold(artists.c.value), needle) > 0)
            .exists()
        )
        rows = rows.where(
            (func.instr(func.casefold(Track.title), needle) > 0) | artist_hit
        )
    return rows


@router.post("/{migration_id}/playlists/{playlist_id}/order")
def change_playlist_order(
    migration_id: int,
    playlist_id: int,
    change: playlist_order.OrderChange,
    request: Request,
) -> dict:
    playlist_order.change_order(request, migration_id, playlist_id, change)
    return {"ok": True}


@router.get("/{migration_id}/tracks")
def get_positions(
    migration_id: int,
    request: Request,
    playlist_id: Annotated[int | None, Query(gt=0)] = None,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    q: Annotated[str | None, Query(max_length=250)] = None,
    status: TrackFilter | None = None,
    sort: TrackOrder = "source",
    after_track_id: Annotated[int | None, Query(gt=0)] = None,
    like_group: Literal["new", "unresolved", "transferred"] | None = None,
    order_view: OrderView | None = None,
    order_filter: OrderFilter = "all",
    copy_likes_to_playlist: bool | None = None,
    changed_track_id: Annotated[int | None, Query(gt=0)] = None,
) -> dict[str, object]:
    with Session(request.app.state.database_engine) as session:
        condition = and_(Match.migration_id == migration_id, Match.track_id == Track.id)
        if playlist_id is not None:
            playlist = session.get(Playlist, playlist_id)
            if playlist is None or playlist.migration_id != migration_id:
                raise ApiError(404, "migration_collection_not_found")
            rows = (
                select(Track, Match, PlaylistItem)
                .select_from(PlaylistItem)
                .outerjoin(Track, Track.id == PlaylistItem.track_id)
                .outerjoin(Match, condition)
                .where(PlaylistItem.playlist_id == playlist_id)
            )
            source_order = PlaylistItem.position
            default_status = "all"
        else:
            snapshot_tracks = (
                select(PlaylistItem.track_id)
                .join(Playlist, Playlist.id == PlaylistItem.playlist_id)
                .where(Playlist.migration_id == migration_id)
            )
            rows = (
                select(Track, Match)
                .outerjoin(Match, condition)
                .where(Track.id.in_(snapshot_tracks))
            )
            source_order = Track.id
            default_status = "attention"
        migration = session.get(Migration, migration_id)
        if migration is None:
            raise ApiError(404, "migration_not_found")
        extra = {}
        if migration.options.get("like_summary"):
            extra["like_summary"] = migration.options["like_summary"]
            extra["reuse_likes_playlist_id"] = migration.options.get(
                "reuse_likes_playlist_id"
            )
        if like_group:
            if playlist_id is not None or not migration.like_sync:
                raise ApiError(400, "invalid_order_query")
            rows = rows.where(Track.id.in_(migration.like_sync["groups"][like_group]))
        positions = {}
        if order_view:
            if (
                playlist_id is None
                or status is not None
                or q
                or sort != "source"
                or after_track_id is not None
            ):
                raise ApiError(400, "invalid_order_query")
            if migration.status != "COMPLETED" and (
                migration.phase != "MATCHING" or migration.confirmed_import is not None
            ):
                raise ApiError(409, "migration_review_unavailable")
            extra, positions = order_page(
                session,
                migration,
                playlist,
                view=order_view,
                display=order_filter,
                offset=offset,
                limit=limit,
                copy_likes=playlist_order.copy_enabled(
                    migration, _copy_likes(migration, copy_likes_to_playlist)
                ),
            )
            if extra["ordered"] and playlist_order.editable(migration):
                extra["draft"] = playlist_order.describe(session, playlist, positions)
            total = extra.pop("total")
            rows = rows.where(PlaylistItem.position.in_(positions.keys()))
            if changed_track_id is not None:
                extra["affected"] = affected_positions(
                    session, migration_id, changed_track_id
                )
        else:
            if playlist_id is None and (
                migration.phase == "MATCHING" or migration.status == "COMPLETED"
            ):
                sources, likes = source_playlists(session, migration)
                extra["order_playlists"] = [
                    {"id": p.id, "name": p.name, "likes": p.id == likes}
                    for p in sources
                ]
                extra["copy_likes_to_playlist"] = playlist_order.copy_enabled(
                    migration, _copy_likes(migration, None)
                )
            rows = _filter_tracks(rows, status or default_status, q)
            if after_track_id is not None:
                rows = rows.where(Track.id > after_track_id)
            # Exclude candidate JSON and source metadata from the count query.
            total = session.scalar(
                select(func.count()).select_from(
                    rows.with_only_columns(Track.id).subquery()
                )
            )
            if sort != "source":
                score = (
                    Match.confidence.asc()
                    if sort == "score_asc"
                    else Match.confidence.desc()
                )
                rows = rows.order_by(score.nulls_last())
            rows = rows.offset(offset).limit(limit)
        items = []
        for row in session.execute(rows.order_by(source_order)):
            track, match = row[:2]
            item = {
                "match": match_summary(match) if match else None,
                "track": track_summary(track) if track else None,
            }
            if playlist_id is not None:
                position = row[2]
                if order_view:
                    item.update(positions[position.position])
                    # The review dialog fetches full candidates only when opened.
                    if match:
                        item["match"]["candidates"] = [
                            {
                                key: c.get(key)
                                for key in ("id", "name", "artists", "url")
                            }
                            for c in match.candidates
                            if match.target_track_id
                            and c.get("id") == match.target_track_id
                        ]
                item.update(
                    position=position.position,
                    added_at=position.added_at,
                    available=position.available,
                    source_album_id=position.source_album_id,
                )
            items.append(item)
        if order_view:
            items.sort(key=lambda r: r["draft_position"])
        return {
            "offset": offset,
            "limit": limit,
            "total": total,
            **extra,
            "migration_status": migration.status,
            "local_review": local_review(migration),
            "staged_enabled": request.app.state.settings.staged_import_enabled
            and migration.phase == "MATCHING",
            "staged_started": bool(migration.options.get("staged_revision")),
            "resume_at": datetime.fromtimestamp(migration.resume_at, UTC)
            if migration.resume_at
            else None,
            "items": items,
        }
