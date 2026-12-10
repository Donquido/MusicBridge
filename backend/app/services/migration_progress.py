from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.database.models import Match, Migration, Playlist, PlaylistItem, Track
from app.services.import_report import build_report
from app.services.matching import pending_count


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
    import_counts = None
    if migration.phase == "FETCHING":
        processed = (
            session.scalar(items.with_only_columns(func.count(PlaylistItem.id))) or 0
        )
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
        total = (
            session.scalar(
                items.with_only_columns(func.count(PlaylistItem.track_id.distinct()))
            )
            or 0
        )
        processed = total - pending_count(session, migration.id)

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
