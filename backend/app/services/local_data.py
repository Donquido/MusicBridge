from contextlib import ExitStack
from itertools import batched

from fastapi import Request
from sqlalchemy import Select, delete, func, or_, select, union, update
from sqlalchemy.orm import Session

from app.api.errors import ApiError
from app.database.models import (
    Connection,
    ImportItem,
    Match,
    Migration,
    Playlist,
    PlaylistItem,
    Track,
)
from app.providers import spotify, yandex


def _migration_ids(connection_id: int | None) -> Select[tuple[int]]:
    ids = select(Migration.id)
    if connection_id is not None:
        ids = ids.where(
            or_(
                Migration.source_connection_id == connection_id,
                Migration.target_connection_id == connection_id,
            )
        )
    return ids


def connection_data_scope(
    session: Session, connection_id: int | None
) -> dict[str, int]:
    if connection_id is not None and session.get(Connection, connection_id) is None:
        raise ApiError(404, "connection_not_found")
    connections = (
        1
        if connection_id is not None
        else session.scalar(select(func.count()).select_from(Connection)) or 0
    )
    migrations = (
        session.scalar(
            select(func.count()).select_from(_migration_ids(connection_id).subquery())
        )
        or 0
    )
    return {"connections": connections, "migrations": migrations}


def _cancel_migrations(session: Session, ids: set[int]) -> None:
    session.execute(
        update(Migration)
        .where(
            Migration.id.in_(ids),
            Migration.status.not_in(
                ("CANCELLED", "COMPLETED", "COMPLETED_WITH_ERRORS")
            ),
        )
        .values(status="CANCELLED", resume_at=None, current_track_id=None)
    )


def _delete_migrations(session: Session, ids: set[int]) -> None:
    if not ids:
        return
    playlists = select(Playlist.id).where(Playlist.migration_id.in_(ids))
    track_ids = list(
        session.scalars(
            union(
                select(PlaylistItem.track_id).where(
                    PlaylistItem.playlist_id.in_(playlists),
                    PlaylistItem.track_id.is_not(None),
                ),
                select(Match.track_id).where(Match.migration_id.in_(ids)),
            )
        )
    )
    session.execute(delete(ImportItem).where(ImportItem.migration_id.in_(ids)))
    session.execute(delete(PlaylistItem).where(PlaylistItem.playlist_id.in_(playlists)))
    session.execute(delete(Match).where(Match.migration_id.in_(ids)))
    session.execute(delete(Playlist).where(Playlist.migration_id.in_(ids)))
    session.execute(delete(Migration).where(Migration.id.in_(ids)))
    for track_batch in batched(track_ids, 500):
        session.execute(
            delete(Track).where(
                Track.id.in_(track_batch),
                ~select(PlaylistItem.id)
                .where(PlaylistItem.track_id == Track.id)
                .exists(),
                ~select(Match.id).where(Match.track_id == Track.id).exists(),
            )
        )


def delete_migration_history(request: Request, migration_id: int) -> None:
    state = request.app.state
    worker = state.migration_worker
    if not worker.available:
        raise ApiError(503, "migration_schema_unavailable")
    ids = {migration_id}
    with state.account_lock:
        with worker.write() as session:
            if session.get(Migration, migration_id) is None:
                raise ApiError(404, "migration_not_found")
            _cancel_migrations(session, ids)
        worker.wait_for_migrations(ids)
        with worker.write() as session:
            _delete_migrations(session, ids)


def erase_connection_data(request: Request, connection_id: int | None = None) -> None:
    state = request.app.state
    worker = state.migration_worker
    if not worker.available:
        raise ApiError(503, "migration_schema_unavailable")
    with state.account_lock:
        with worker.write() as session:
            if connection_id is None:
                spotify_ids = list(
                    session.scalars(
                        select(Connection.id).where(
                            Connection.provider == spotify.PROVIDER
                        )
                    )
                )
                wait_for_yandex = True
                session.execute(update(Connection).values(encrypted_credentials=b""))
            else:
                account = session.get(Connection, connection_id)
                if account is None:
                    raise ApiError(404, "connection_not_found")
                spotify_ids = (
                    [connection_id] if account.provider == spotify.PROVIDER else []
                )
                wait_for_yandex = account.provider == yandex.PROVIDER
                account.encrypted_credentials = b""
            ids = set(session.scalars(_migration_ids(connection_id)))
            _cancel_migrations(session, ids)
        if spotify_ids or connection_id is None:
            state.spotify_authorization.clear()
        worker.wait_for_migrations(ids)
        # A request already holding a token may finish. New reads see disabled credentials.
        with ExitStack() as stack:
            if wait_for_yandex:
                stack.enter_context(state.yandex_read_lock)
            for spotify_id in sorted(spotify_ids):
                stack.enter_context(
                    state.spotify_authorization.connection_lock(spotify_id)
                )
            with worker.write() as session:
                _delete_migrations(session, ids)
                if connection_id is None:
                    session.execute(delete(Track))
                    session.execute(delete(Connection))
                else:
                    session.execute(
                        delete(Connection).where(Connection.id == connection_id)
                    )
