from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import UTC, datetime

from sqlalchemy import Engine, select, update
from sqlalchemy.orm import Session

from app.api.errors import ApiError
from app.api.spotify_auth import SpotifySession
from app.database.models import WAITING_PLAYLIST_RESOLUTION, Migration, Playlist
from app.logging_config import logger
from app.providers.spotify import (
    ReauthorizationRequired,
    SpotifyError,
    WriteOutcomeUnknown,
)
from app.services.import_plan import Destination, ImportPlan

CREATING = "CREATING"
UNCERTAIN = "CREATE_UNCERTAIN"
CREATED = "CREATED"
SKIPPED = "CREATION_SKIPPED"
REJECTED = "CREATION_FAILED"
UNKNOWN_OUTCOME = "spotify_playlist_creation_unknown"


def private_destinations(plan: ImportPlan) -> dict[int, Destination]:
    return {
        collection.playlist_id: destination
        for collection in plan.collections
        for destination in collection.destinations
        if destination.kind == "private_playlist"
    }


def _pending_playlists(session: Session, plan: ImportPlan) -> dict[int, Destination]:
    destinations = private_destinations(plan)
    if not destinations:
        return {}
    rows = {
        row.id: row
        for row in session.scalars(
            select(Playlist).where(
                Playlist.migration_id == plan.migration_id,
                Playlist.id.in_(destinations),
            )
        )
    }
    for playlist_id, destination in destinations.items():
        if destination.target_id and (
            playlist_id not in rows
            or rows[playlist_id].target_playlist_id != destination.target_id
        ):
            raise ApiError(409, "playlist_destination_not_confirmed")
    if rows.keys() != destinations.keys():
        raise ApiError(409, "playlist_creation_plan_invalid")
    return {
        playlist_id: destination
        for playlist_id, destination in destinations.items()
        if rows[playlist_id].target_playlist_id is None
        and rows[playlist_id].creation_status != SKIPPED
    }


def queue_playlist_creation(
    session: Session, migration: Migration, plan: ImportPlan
) -> bool:
    if not _pending_playlists(session, plan):
        return False
    if (
        session.scalar(select(Migration.id).where(Migration.active_slot == 1))
        is not None
    ):
        raise ApiError(409, "migration_already_active")
    migration.phase = migration.status = "IMPORTING"
    return True


def recover_playlist_creations(
    session: Session, migration_id: int | None = None
) -> None:
    scope = () if migration_id is None else (Playlist.migration_id == migration_id,)
    session.execute(
        update(Playlist)
        .where(*scope, Playlist.creation_status == CREATING)
        .values(creation_status=UNCERTAIN, creation_error=UNKNOWN_OUTCOME)
    )
    unresolved = select(Playlist.migration_id).where(
        *scope, Playlist.creation_status == UNCERTAIN
    )
    session.execute(
        update(Migration)
        .where(
            Migration.id.in_(unresolved),
            Migration.phase == "IMPORTING",
            Migration.status.in_(("IMPORTING", "PAUSED")),
        )
        .values(status=WAITING_PLAYLIST_RESOLUTION, error_message=UNKNOWN_OUTCOME)
    )


def bind_created_playlist(session: Session, row: Playlist, target_id: str) -> None:
    linked = session.scalar(
        select(Playlist.id)
        .where(Playlist.target_playlist_id == target_id, Playlist.id != row.id)
        .limit(1)
    )
    if linked is not None:
        raise ApiError(409, "spotify_playlist_already_bound")
    row.target_playlist_id = target_id
    row.creation_status = CREATED
    row.creation_error = None


def _wait_for_resolution(migration: Migration, playlist: Playlist, error: str) -> None:
    playlist.creation_status = UNCERTAIN
    playlist.creation_error = error
    if migration.status in ("IMPORTING", "PAUSED"):
        migration.status = WAITING_PLAYLIST_RESOLUTION
        migration.error_message = UNKNOWN_OUTCOME
        logger.warning(
            "migration_interrupted",
            extra={
                "migration_id": migration.id,
                "phase": migration.phase,
                "status": migration.status,
                "reason": error,
            },
        )


def _begin_creation(
    write: Callable[[], AbstractContextManager[Session]],
    migration_id: int,
    playlist_id: int,
) -> bool:
    with write() as session:
        migration = session.get_one(Migration, migration_id)
        if migration.status != "IMPORTING":
            return False
        playlist = session.get_one(Playlist, playlist_id)
        if playlist.creation_status in (CREATING, UNCERTAIN):
            _wait_for_resolution(
                migration, playlist, playlist.creation_error or UNKNOWN_OUTCOME
            )
            return False
        playlist.creation_status = CREATING
        playlist.creation_attempted_at = datetime.now(UTC).replace(tzinfo=None)
        playlist.creation_error = None
    return True


def _create_one(
    reader: SpotifySession,
    destination: Destination,
    migration_id: int,
    playlist_id: int,
    *,
    can_run: Callable[[], bool],
    write: Callable[[], AbstractContextManager[Session]],
) -> bool:
    if not can_run() or not _begin_creation(write, migration_id, playlist_id):
        return False
    if not can_run():
        with write() as session:
            session.get_one(Playlist, playlist_id).creation_status = REJECTED
        return False

    try:
        target_id = reader.create_private_playlist(
            destination.name, destination.description
        )
    except (SpotifyError, ApiError) as exc:
        # Only a definitive rejection can clear the durable in-flight marker.
        rejected = isinstance(exc, ApiError) or exc.upstream_status in (
            400,
            401,
            403,
            404,
            429,
        )
        with write() as session:
            playlist = session.get_one(Playlist, playlist_id)
            if rejected:
                playlist.creation_status = REJECTED
                playlist.creation_error = exc.code
            else:
                error = (
                    UNKNOWN_OUTCOME
                    if isinstance(exc, WriteOutcomeUnknown)
                    else exc.code
                )
                _wait_for_resolution(
                    session.get_one(Migration, migration_id), playlist, error
                )
        if rejected:
            raise
        return False

    with write() as session:
        playlist = session.get_one(Playlist, playlist_id)
        try:
            bind_created_playlist(session, playlist, target_id)
        except ApiError as exc:
            _wait_for_resolution(
                session.get_one(Migration, migration_id), playlist, exc.code
            )
            return False
        session.get_one(Migration, migration_id).rate_limit_retried = False
    return True


def run_playlist_creation(
    engine: Engine,
    plan: ImportPlan,
    *,
    open_reader: Callable[[int], AbstractContextManager[SpotifySession]],
    can_run: Callable[[], bool],
    write: Callable[[], AbstractContextManager[Session]],
) -> bool:
    with Session(engine) as session:
        pending = _pending_playlists(session, plan)
    if not pending or not can_run():
        return can_run()

    with open_reader(plan.target_connection_id) as reader:
        if reader.account_id != plan.target_account_id:
            raise ReauthorizationRequired
        for playlist_id, destination in pending.items():
            if not _create_one(
                reader,
                destination,
                plan.migration_id,
                playlist_id,
                can_run=can_run,
                write=write,
            ):
                return False
    return can_run()
