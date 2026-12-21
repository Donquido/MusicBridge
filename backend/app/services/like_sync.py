"""One-way likes comparison. Source identities and library URIs have different roles."""

from collections import defaultdict, deque
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.errors import ApiError
from app.database.models import ImportItem, Match, Migration, Playlist, PlaylistItem

if TYPE_CHECKING:
    from app.services.import_plan import ImportPlan

CONFIRMED = ("SAVED", "ALREADY_SAVED", "CONFIRMED_AFTER_ATTEMPT", "IMPORTED")
REMOVED = "REMOVED_FROM_LIBRARY"


def history(source: int, target: int):
    return (
        Migration.source_connection_id == source,
        Migration.target_connection_id == target,
        Migration.status == "COMPLETED",
        Playlist.source_playlist_id == "liked_tracks",
    )


def copies(session: Session, source: int, target: int) -> list[dict]:
    rows = session.scalars(
        select(Playlist)
        .join(Migration)
        .where(
            *history(source, target),
            Playlist.creation_status == "CREATED",
            Playlist.creation_attempted_at.is_not(None),
            Playlist.filled_at.is_not(None),
            Playlist.fill_snapshot_id.is_not(None),
            Playlist.target_playlist_id.is_not(None),
        )
        .order_by(Migration.completed_at.desc(), Migration.id.desc())
    )
    result = {}
    for p in rows:
        result.setdefault(
            p.target_playlist_id,
            {
                "id": p.id,
                "migration_id": p.migration_id,
                "name": p.name,
                "target_id": p.target_playlist_id,
            },
        )
    return list(result.values())


def selected_copy(session: Session, source: int, target: int, pid: int) -> Playlist:
    if not any(c["id"] == pid for c in copies(session, source, target)):
        raise ApiError(409, "like_copy_unavailable")
    return session.get_one(Playlist, pid)


def protected_uris(session: Session, job: Migration) -> set[str]:
    return set(
        session.scalars(
            select(ImportItem.track_uri)
            .join(Migration)
            .where(
                Migration.source_connection_id == job.source_connection_id,
                Migration.target_connection_id == job.target_connection_id,
                Migration.id != job.id,
                ImportItem.target_playlist_id.is_(None),
                ImportItem.track_uri.is_not(None),
                ImportItem.status.in_((*CONFIRMED, REMOVED)),
            )
            .distinct()
        )
    )


def compare(session: Session, job: Migration) -> None:
    if not job.options.get("include_likes") or job.like_sync is not None:
        return
    likes = session.scalar(
        select(Playlist).where(
            Playlist.migration_id == job.id,
            Playlist.source_playlist_id == "liked_tracks",
        )
    )
    if not likes:
        return
    current = set(
        session.scalars(
            select(PlaylistItem.track_id).where(
                PlaylistItem.playlist_id == likes.id, PlaylistItem.track_id.is_not(None)
            )
        )
    )
    previous = session.execute(
        select(Migration.id, Playlist.id)
        .join(Playlist)
        .where(*history(job.source_connection_id, job.target_connection_id))
        .order_by(Migration.completed_at.desc(), Migration.id.desc())
    ).all()
    # Confirmed writes of an interrupted job still protect removed URIs, but
    # only a completed migration can be the baseline of a new comparison.
    protected = protected_uris(session, job)
    known = set()
    transferred = set()
    if previous:
        ids = [mid for mid, _ in previous]
        known = set(
            session.scalars(
                select(PlaylistItem.track_id)
                .where(
                    PlaylistItem.playlist_id.in_([pid for _, pid in previous]),
                    PlaylistItem.track_id.in_(current),
                )
                .distinct()
            )
        )
        # Keep candidate JSON out of the scan across earlier snapshots. Several
        # source tracks may share one confirmed Spotify URI.
        chosen = {}
        for track, match, status, uri in session.execute(
            select(Match.track_id, Match.id, Match.status, ImportItem.track_uri)
            .join_from(Match, Migration)
            .join(Playlist, Playlist.migration_id == Migration.id)
            .join(
                PlaylistItem,
                (PlaylistItem.playlist_id == Playlist.id)
                & (PlaylistItem.track_id == Match.track_id),
            )
            .outerjoin(
                ImportItem,
                (ImportItem.migration_id == Match.migration_id)
                & ImportItem.target_playlist_id.is_(None)
                & (ImportItem.track_uri == "spotify:track:" + Match.target_track_id)
                & ImportItem.status.in_((*CONFIRMED, REMOVED)),
            )
            .where(
                Match.migration_id.in_(ids),
                Playlist.source_playlist_id == "liked_tracks",
                Match.track_id.in_(known),
            )
            .order_by(Migration.completed_at.desc(), Migration.id.desc())
        ):
            if track in chosen:
                continue
            if status == "MATCHED" and uri:
                transferred.add(track)
                chosen[track] = match
            elif status in {"NOT_FOUND", "SKIPPED", "REVIEW_REQUIRED"}:
                chosen[track] = match
        for old in session.scalars(select(Match).where(Match.id.in_(chosen.values()))):
            session.add(
                Match(
                    migration_id=job.id,
                    track_id=old.track_id,
                    status=old.status,
                    target_track_id=old.target_track_id,
                    candidates=old.candidates,
                    manually_selected=old.manually_selected,
                    confidence=old.confidence,
                    reasons=old.reasons,
                )
            )
    groups = {
        "new": sorted(current - known),
        "unresolved": sorted((current & known) - transferred),
        "transferred": sorted(transferred),
    }
    job.like_sync = {"groups": groups, "protected": sorted(protected)}
    job.options = {
        **job.options,
        "like_summary": {
            "previous_id": previous[0][0] if previous else None,
            **{key: len(value) for key, value in groups.items()},
            "restore": job.options.get("restore_removed_likes", False),
        },
    }


def plan_copy(session: Session, job: Migration, plan: "ImportPlan") -> None:
    pid = job.options.get("reuse_likes_playlist_id")
    if not pid or not plan.copy_likes_to_playlist or job.options.get("staged_revision"):
        return
    old = selected_copy(
        session, job.source_connection_id, job.target_connection_id, pid
    )
    collection = next(
        c for c in plan.collections if c.source_playlist_id == "liked_tracks"
    )
    dest = next(d for d in collection.destinations if d.kind == "private_playlist")
    candidates = defaultdict(deque)
    for pos in collection.positions:
        if pos.decision == "READY":
            candidates[
                (pos.source_track_id, f"spotify:track:{pos.target_track_id}")
            ].append(pos.source_position)
    previous = []
    for track_id, uri, index, status in session.execute(
        select(
            Match.track_id,
            ImportItem.track_uri,
            ImportItem.target_position,
            ImportItem.status,
        )
        .join(ImportItem, ImportItem.match_id == Match.id)
        .where(
            ImportItem.migration_id == old.migration_id,
            ImportItem.target_playlist_id == old.target_playlist_id,
        )
        .order_by(ImportItem.target_position)
    ):
        choices = candidates[(track_id, uri)]
        if not choices or status not in CONFIRMED or index != len(previous):
            raise ApiError(409, "like_copy_conflict")
        previous.append(choices.popleft())
    existing = set(previous)
    if [i for i in dest.source_positions if i in existing] != previous:
        raise ApiError(409, "like_copy_conflict")
    dest.target_id = old.target_playlist_id
    dest.reuse_snapshot = old.fill_snapshot_id
    dest.previous_positions = previous
    dest.desired_positions = dest.source_positions
    dest.source_positions = [i for i in dest.desired_positions if i not in existing]


def bind_copy(session: Session, job: Migration, plan: "ImportPlan") -> None:
    for collection in plan.collections:
        for dest in collection.destinations:
            if not dest.reuse_snapshot:
                continue
            old = selected_copy(
                session,
                job.source_connection_id,
                job.target_connection_id,
                job.options["reuse_likes_playlist_id"],
            )
            row = session.get_one(Playlist, collection.playlist_id)
            row.target_playlist_id = dest.target_id
            row.creation_status = "CREATED"
            row.creation_attempted_at = old.creation_attempted_at
            row.fill_snapshot_id = dest.reuse_snapshot
            session.flush()
            positions = {p.source_position: p for p in collection.positions}
            for index, source in enumerate(dest.previous_positions):
                p = positions[source]
                session.add(
                    ImportItem(
                        migration_id=job.id,
                        match_id=p.match_id,
                        target_playlist_id=dest.target_id,
                        source_position=source,
                        target_position=index,
                        track_uri=f"spotify:track:{p.target_track_id}",
                        status="ALREADY_SAVED",
                    )
                )
