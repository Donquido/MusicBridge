import re
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from app.api.errors import ApiError
from app.api.spotify_auth import SpotifySession
from app.database.models import ImportItem, Migration
from app.logging_config import logger
from app.providers.spotify import (
    LIBRARY_BATCH_SIZE,
    ReauthorizationRequired,
    SpotifyError,
    WriteOutcomeUnknown,
)
from app.services.import_plan import ImportPlan
from app.services.like_sync import REMOVED, protected_uris

FINISHED_ITEMS = ("ALREADY_SAVED", "SAVED", "CONFIRMED_AFTER_ATTEMPT", REMOVED)


@dataclass(frozen=True)
class QueuedLike:
    id: int
    uri: str


def queue_liked_import(
    session: Session, migration: Migration, plan: ImportPlan
) -> bool:
    if migration.phase == "IMPORTING":
        return False

    items: dict[str, int] = {}
    has_likes = False
    for collection in plan.collections:
        for destination in collection.destinations:
            if destination.kind != "liked_songs":
                continue
            has_likes = True
            positions = {
                position.source_position: position for position in collection.positions
            }
            for offset in destination.source_positions:
                position = positions.get(offset)
                if (
                    position is None
                    or position.decision != "READY"
                    or position.match_id is None
                    or not position.target_track_id
                    or not re.fullmatch(r"[A-Za-z0-9]{22}", position.target_track_id)
                ):
                    raise ApiError(409, "liked_import_plan_invalid")
                items.setdefault(
                    f"spotify:track:{position.target_track_id}", position.match_id
                )
    if not has_likes:
        return False

    if (
        session.scalar(select(Migration.id).where(Migration.active_slot == 1))
        is not None
    ):
        raise ApiError(409, "migration_already_active")
    protected = (
        set((migration.like_sync or {}).get("protected", []))
        | protected_uris(session, migration)
        if not migration.options.get("restore_removed_likes")
        else set()
    )
    session.add_all(
        ImportItem(
            migration_id=migration.id,
            match_id=match_id,
            track_uri=uri,
            batch_index=index // LIBRARY_BATCH_SIZE,
            status="CHECK_ONLY" if uri in protected else "PENDING",
        )
        for index, (uri, match_id) in enumerate(items.items())
    )
    migration.phase = migration.status = "IMPORTING"
    return True


def liked_items_for(migration_id: int):
    return (
        ImportItem.migration_id == migration_id,
        ImportItem.target_playlist_id.is_(None),
        ImportItem.track_uri.is_not(None),
    )


def _next_batch(engine: Engine, migration_id: int) -> list[QueuedLike]:
    pending = (
        *liked_items_for(migration_id),
        ImportItem.status.not_in(FINISHED_ITEMS),
    )
    batch_index = (
        select(func.min(ImportItem.batch_index)).where(*pending).scalar_subquery()
    )
    with Session(engine) as session:
        return [
            QueuedLike(item_id, uri)
            for item_id, uri in session.execute(
                select(ImportItem.id, ImportItem.track_uri)
                .where(*pending, ImportItem.batch_index == batch_index)
                .order_by(ImportItem.id)
            )
        ]


def _items(session: Session, batch: list[QueuedLike]) -> dict[int, ImportItem]:
    return {
        item.id: item
        for item in session.scalars(
            select(ImportItem).where(ImportItem.id.in_([item.id for item in batch]))
        )
    }


def _note_error(
    write: Callable[[], AbstractContextManager[Session]],
    batch: list[QueuedLike],
    code: str,
) -> None:
    with write() as session:
        for row in _items(session, batch).values():
            row.error_message = code


def _check_presence(
    reader: SpotifySession,
    batch: list[QueuedLike],
    write: Callable[[], AbstractContextManager[Session]],
) -> list[QueuedLike]:
    try:
        present = reader.liked_tracks_contains([item.uri for item in batch])
    except (SpotifyError, ApiError) as exc:
        _note_error(write, batch, exc.code)
        raise
    missing = []
    with write() as session:
        items = _items(session, batch)
        for item, exists in zip(batch, present, strict=True):
            row = items[item.id]
            if row.initially_saved is None:
                row.initially_saved = exists
            if not exists:
                if row.status == "CHECK_ONLY":
                    row.status = REMOVED
                    row.error_message = None
                    continue
                missing.append(item)
                continue
            if row.save_attempts:
                row.status = "CONFIRMED_AFTER_ATTEMPT"
                row.imported_at = datetime.now(UTC).replace(tzinfo=None)
            else:
                row.status = "ALREADY_SAVED"
            row.error_message = None
    return missing


def _save_batch(
    reader: SpotifySession,
    migration_id: int,
    attempt: list[QueuedLike],
    *,
    can_run: Callable[[], bool],
    write: Callable[[], AbstractContextManager[Session]],
) -> None:
    with write() as session:
        migration = session.get_one(Migration, migration_id)
        if migration.status != "IMPORTING":
            return
        for row in _items(session, attempt).values():
            row.status = "IN_FLIGHT"
            row.save_attempts += 1
            row.error_message = None
    if not can_run():
        return
    try:
        reader.save_liked_tracks([item.uri for item in attempt])
    except WriteOutcomeUnknown as exc:
        _note_error(write, attempt, exc.code)
        # Reconcile a lost acknowledgement once. Any remaining writes require a retry.
        if not can_run() or _check_presence(reader, attempt, write):
            raise
    except (SpotifyError, ApiError) as exc:
        _note_error(write, attempt, exc.code)
        raise
    else:
        with write() as session:
            now = datetime.now(UTC).replace(tzinfo=None)
            for row in _items(session, attempt).values():
                row.status = "SAVED"
                row.imported_at = now


def run_liked_import(
    engine: Engine,
    plan: ImportPlan,
    *,
    open_reader: Callable[[int], AbstractContextManager[SpotifySession]],
    can_run: Callable[[], bool],
    write: Callable[[], AbstractContextManager[Session]],
) -> bool:
    migration_id = plan.migration_id
    batch = _next_batch(engine, migration_id)
    if not batch:
        return can_run()

    with open_reader(plan.target_connection_id) as reader:
        if reader.account_id != plan.target_account_id:
            raise ReauthorizationRequired
        while batch:
            if not can_run():
                return False
            missing = _check_presence(reader, batch, write)
            if missing:
                if not can_run():
                    return False
                _save_batch(reader, migration_id, missing, can_run=can_run, write=write)
            with write() as session:
                session.get_one(Migration, migration_id).rate_limit_retried = False
            if can_run():
                logger.info(
                    "import_batch_processed",
                    extra={
                        "migration_id": migration_id,
                        "phase": "IMPORTING",
                        "destination": "liked_songs",
                        "items": len(batch),
                        "present_on_check": len(batch) - len(missing),
                    },
                )
            batch = _next_batch(engine, migration_id)
    return can_run()
