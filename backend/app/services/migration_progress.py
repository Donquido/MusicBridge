from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.database.models import (
    Match,
    Migration,
    Playlist,
    PlaylistItem,
    SearchQueue,
    Track,
)
from app.services.import_report import build_report
from app.services.matching import BUDGET_EXHAUSTED, _pending_ids, pending_count
from app.services.spotify_usage import usage_summary


def migration_progress(session: Session, migration: Migration) -> dict[str, object]:
    items = (
        select(PlaylistItem)
        .join(Playlist, Playlist.id == PlaylistItem.playlist_id)
        .where(Playlist.migration_id == migration.id)
    )
    counts = dict(
        session.execute(
            select(Match.status, func.count())
            .where(Match.migration_id == migration.id)
            .group_by(Match.status)
        ).all()
    )
    positions, unique_tracks = session.execute(
        items.with_only_columns(
            func.count(PlaylistItem.id), func.count(PlaylistItem.track_id.distinct())
        )
    ).one()
    remaining = pending_count(session, migration.id)
    matched_tracks = unique_tracks - remaining
    search = None
    if migration.options.get("two_pass") and migration.phase == "MATCHING":
        queued = (
            session.scalar(
                select(func.count())
                .select_from(SearchQueue)
                .where(
                    SearchQueue.migration_id == migration.id,
                    SearchQueue.pass_number == 2,
                    SearchQueue.track_id.in_(_pending_ids(migration.id)),
                )
            )
            or 0
        )
        search = {
            "pass_number": 2 if migration.options.get("extended_started") else 1,
            "extended_remaining": queued,
            "deferred": migration.options.get("defer_extended", False),
            "exhausted": session.scalar(
                select(func.count())
                .select_from(Match)
                .where(
                    Match.migration_id == migration.id,
                    Match.error_message == BUDGET_EXHAUSTED,
                )
            ),
        }

    import_counts = None
    if migration.phase == "FETCHING":
        processed = positions
        collections, known_sizes, total = session.execute(
            select(
                func.count(),
                func.count(Playlist.source_count),
                func.sum(Playlist.source_count),
            )
            .select_from(Playlist)
            .where(Playlist.migration_id == migration.id)
        ).one()
        if not collections or known_sizes != collections:
            total = None
    elif migration.phase == "IMPORTING":
        report = build_report(session, migration, for_progress=True)
        import_counts = report.summary["counts"]
        total = report.summary["destination_positions"]
        processed = total - import_counts["pending"]
    else:
        total = unique_tracks
        processed = matched_tracks
        if search and search["pass_number"] == 1:
            processed = min(total, matched_tracks + search["extended_remaining"])
        elif search:
            total = max(remaining, migration.options["extended_total"])
            processed = total - remaining

    track = None
    if migration.current_track_id is not None:
        row = session.execute(
            select(Track.title, Track.artists).where(
                Track.id == migration.current_track_id
            )
        ).one_or_none()
        if row is not None:
            track = {"title": row.title, "artists": row.artists}

    return {
        "id": migration.id,
        "search": search,
        "spotify_usage": dict(
            usage_summary(session, migration.id),
            positions=positions,
            unique_tracks=unique_tracks,
            processed_tracks=matched_tracks,
        ),
        "quota_auto_resume": migration.quota_auto_resume,
        "auto_resume_pending": migration.auto_resume_pending,
        "status": migration.status,
        "phase": migration.phase,
        "error": migration.error_message,
        "resume_at": datetime.fromtimestamp(migration.resume_at, UTC)
        if migration.resume_at is not None
        else None,
        "current_track": track,
        "total": total,
        "processed": processed,
        "counts": counts,
        "import_counts": import_counts,
    }
