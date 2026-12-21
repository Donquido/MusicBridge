import re
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import batched

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app.api.errors import ApiError
from app.api.spotify_auth import SpotifySession
from app.database.models import ImportItem, Migration, Playlist
from app.logging_config import logger
from app.providers.spotify import (
    PLAYLIST_ADD_LIMIT,
    PLAYLIST_ID_PATTERN,
    ReauthorizationRequired,
    SpotifyError,
    WriteOutcomeUnknown,
)
from app.services.import_plan import Destination, ImportPlan, PlannedCollection
from app.services.playlist_creation import CREATED, SKIPPED, private_destinations

CONTENT_CONFLICT = "spotify_playlist_content_conflict"
FINISHED_BATCH = ("SAVED", "CONFIRMED_AFTER_ATTEMPT")


@dataclass(frozen=True)
class PlaylistTarget:
    id: int
    spotify_id: str


@dataclass(frozen=True)
class ObservedContent:
    snapshot: str
    batch_present: bool = False


def playlist_items_for(migration_id: int, target_id: str | None):
    return (
        ImportItem.migration_id == migration_id,
        ImportItem.target_playlist_id == target_id,
        ImportItem.target_position.is_not(None),
    )


def queue_playlist_filling(
    session: Session, migration: Migration, plan: ImportPlan
) -> bool:
    pending = select(Playlist.id).where(
        Playlist.migration_id == migration.id,
        Playlist.id.in_(private_destinations(plan)),
        Playlist.filled_at.is_(None),
    )
    if session.scalar(pending.limit(1)) is None:
        return False
    if (
        session.scalar(select(Migration.id).where(Migration.active_slot == 1))
        is not None
    ):
        raise ApiError(409, "migration_already_active")
    migration.phase = migration.status = "IMPORTING"
    return True


def _planned_items(
    collection: PlannedCollection, destination: Destination
) -> list[tuple[int, int, str]]:
    positions = {
        position.source_position: position for position in collection.positions
    }
    items = []
    for source_position in destination.source_positions:
        position = positions.get(source_position)
        if (
            position is None
            or position.decision != "READY"
            or position.match_id is None
            or not position.target_track_id
            or not re.fullmatch(r"[A-Za-z0-9]{22}", position.target_track_id)
        ):
            raise ApiError(409, "playlist_filling_plan_invalid")
        items.append(
            (
                source_position,
                position.match_id,
                f"spotify:track:{position.target_track_id}",
            )
        )
    return items


def _initialize_targets(session: Session, plan: ImportPlan) -> list[PlaylistTarget]:
    destinations = private_destinations(plan)
    targets = []
    for collection in plan.collections:
        if collection.playlist_id not in destinations:
            continue
        row = session.get(Playlist, collection.playlist_id)
        if row is None or row.migration_id != plan.migration_id:
            raise ApiError(409, "playlist_filling_plan_invalid")
        if row.creation_status == SKIPPED or row.filled_at is not None:
            continue
        target_id = row.target_playlist_id
        if (
            row.creation_status != CREATED
            or not target_id
            or not re.fullmatch(PLAYLIST_ID_PATTERN, target_id)
        ):
            raise ApiError(409, "playlist_destination_not_confirmed")

        destination = destinations[row.id]
        prefix = destination.previous_positions
        planned = _planned_items(
            collection,
            destination.model_copy(
                update={"source_positions": prefix + destination.source_positions}
            ),
        )
        stored = list(
            session.execute(
                select(
                    ImportItem.source_position,
                    ImportItem.match_id,
                    ImportItem.track_uri,
                    ImportItem.target_position,
                    ImportItem.batch_index,
                )
                .where(
                    ImportItem.migration_id == plan.migration_id,
                    ImportItem.target_playlist_id == target_id,
                )
                .order_by(ImportItem.target_position)
            )
        )
        expected = [
            (*item, index, index // PLAYLIST_ADD_LIMIT)
            for index, item in enumerate(planned)
        ]
        if stored != expected and stored != expected[: len(prefix)]:
            raise ApiError(409, "playlist_journal_conflict")
        if len(stored) < len(expected):
            session.add_all(
                ImportItem(
                    migration_id=plan.migration_id,
                    match_id=match_id,
                    target_playlist_id=target_id,
                    source_position=source_position,
                    target_position=index,
                    track_uri=uri,
                    batch_index=index // PLAYLIST_ADD_LIMIT,
                    status="PENDING",
                )
                for index, (source_position, match_id, uri) in enumerate(
                    planned[len(prefix) :], start=len(prefix)
                )
            )
        targets.append(PlaylistTarget(row.id, target_id))
    return targets


def _observe(
    reader: SpotifySession,
    target: PlaylistTarget,
    before: list[str],
    *,
    can_run: Callable[[], bool],
    known_snapshot: str | None = None,
    after: list[str] | None = None,
) -> ObservedContent | None:
    if not can_run():
        return None
    snapshot = reader.playlist_snapshot(target.spotify_id)
    # A previously verified or acknowledged version needs no new page reads.
    if after is None and snapshot == known_snapshot:
        return ObservedContent(snapshot)
    lengths = {len(before), len(after)} if after is not None else {len(before)}
    observed: list[str | None] = []
    total: int | None = None
    while total is None or len(observed) < total:
        if not can_run():
            return None
        page = reader.playlist_items_page(target.spotify_id, len(observed))
        if page.total not in lengths or (total is not None and total != page.total):
            raise ApiError(409, CONTENT_CONFLICT)
        total = page.total
        if page.offset != len(observed):
            raise SpotifyError(502, "spotify_invalid_response")
        observed.extend(entry.item.uri if entry.item else None for entry in page.items)
        has_more = len(observed) < total
        if (
            len(observed) > total
            or bool(page.next) != has_more
            or (has_more and not page.items)
        ):
            raise SpotifyError(502, "spotify_invalid_response")
    if not can_run():
        return None
    # Paging must have read a single version, including when two edits preserve length.
    if reader.playlist_snapshot(target.spotify_id) != snapshot:
        raise ApiError(409, CONTENT_CONFLICT)
    if observed == before:
        return ObservedContent(snapshot)
    if after is not None and observed == after:
        return ObservedContent(snapshot, batch_present=True)
    raise ApiError(409, CONTENT_CONFLICT)


def _batch_items(session: Session, batch: Sequence[ImportItem]):
    return session.scalars(
        select(ImportItem).where(ImportItem.id.in_([item.id for item in batch]))
    )


def _save_batch_result(
    write: Callable[[], AbstractContextManager[Session]],
    migration_id: int,
    target: PlaylistTarget,
    batch: Sequence[ImportItem],
    result: str,
    snapshot: str,
) -> None:
    with write() as session:
        now = datetime.now(UTC).replace(tzinfo=None)
        for row in _batch_items(session, batch):
            row.status = result
            row.imported_at = now
            row.error_message = None
        session.get_one(Playlist, target.id).fill_snapshot_id = snapshot
        session.get_one(Migration, migration_id).rate_limit_retried = False
    logger.info(
        "import_batch_processed",
        extra={
            "migration_id": migration_id,
            "phase": "IMPORTING",
            "destination": "private_playlist",
            "items": len(batch),
            "outcome": result,
        },
    )


def _deliver_batch(
    reader: SpotifySession,
    migration_id: int,
    target: PlaylistTarget,
    batch: Sequence[ImportItem],
    expected: list[str],
    snapshot: str | None,
    *,
    can_run: Callable[[], bool],
    write: Callable[[], AbstractContextManager[Session]],
) -> str | None:
    attempted = batch[0].status == "IN_FLIGHT"
    start = batch[0].target_position
    assert start is not None
    end = start + len(batch)

    def verify(*, possible_append: bool) -> ObservedContent | None:
        return _observe(
            reader,
            target,
            expected[:start],
            can_run=can_run,
            known_snapshot=None if possible_append else snapshot,
            after=expected[:end] if possible_append else None,
        )

    try:
        observation = verify(possible_append=attempted)
        if observation is None:
            return None
        if not observation.batch_present:
            with write() as session:
                if session.get_one(Migration, migration_id).status != "IMPORTING":
                    return None
                for row in _batch_items(session, batch):
                    row.status = "IN_FLIGHT"
                    row.save_attempts += 1
                    row.error_message = None
            if not can_run():
                return None
            try:
                snapshot = reader.add_playlist_items(
                    target.spotify_id, expected[start:end], start
                )
                if snapshot == observation.snapshot:
                    raise WriteOutcomeUnknown(502)
            except WriteOutcomeUnknown:
                observation = verify(possible_append=True)
                if observation is None or not observation.batch_present:
                    raise
            else:
                _save_batch_result(
                    write, migration_id, target, batch, "SAVED", snapshot
                )
                return snapshot
        _save_batch_result(
            write,
            migration_id,
            target,
            batch,
            "CONFIRMED_AFTER_ATTEMPT",
            observation.snapshot,
        )
        return observation.snapshot
    except (SpotifyError, ApiError) as exc:
        with write() as session:
            for row in _batch_items(session, batch):
                row.error_message = exc.code
        raise


def _fill_playlist(
    engine: Engine,
    reader: SpotifySession,
    migration_id: int,
    target: PlaylistTarget,
    *,
    can_run: Callable[[], bool],
    write: Callable[[], AbstractContextManager[Session]],
) -> bool:
    with Session(engine) as session:
        snapshot = session.get_one(Playlist, target.id).fill_snapshot_id
        rows = session.scalars(
            select(ImportItem)
            .where(*playlist_items_for(migration_id, target.spotify_id))
            .order_by(ImportItem.target_position)
        ).all()
    expected = []
    for row in rows:
        assert row.track_uri is not None
        expected.append(row.track_uri)
    unfinished = (row for row in rows if row.status not in FINISHED_BATCH)
    for batch in batched(unfinished, PLAYLIST_ADD_LIMIT):
        snapshot = _deliver_batch(
            reader,
            migration_id,
            target,
            batch,
            expected,
            snapshot,
            can_run=can_run,
            write=write,
        )
        if snapshot is None:
            return False

    verified = _observe(reader, target, expected, can_run=can_run)
    if verified is None:
        return False
    with write() as session:
        row = session.get_one(Playlist, target.id)
        row.fill_snapshot_id = verified.snapshot
        row.filled_at = datetime.now(UTC).replace(tzinfo=None)
        session.get_one(Migration, migration_id).rate_limit_retried = False
    return can_run()


def run_playlist_filling(
    engine: Engine,
    plan: ImportPlan,
    *,
    open_reader: Callable[[int], AbstractContextManager[SpotifySession]],
    can_run: Callable[[], bool],
    write: Callable[[], AbstractContextManager[Session]],
) -> bool:
    if not can_run():
        return False
    with write() as session:
        targets = _initialize_targets(session, plan)
    if not targets:
        return can_run()
    with open_reader(plan.target_connection_id) as reader:
        if reader.account_id != plan.target_account_id:
            raise ReauthorizationRequired
        for target in targets:
            if not _fill_playlist(
                engine, reader, plan.migration_id, target, can_run=can_run, write=write
            ):
                return False
    return can_run()
