from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import asdict

from sqlalchemy import Engine, Select, func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from app.database.models import Match, Migration, Playlist, PlaylistItem, Track
from app.matching.normalizer import normalize_track
from app.matching.scorer import MatchThresholds, MatchTrack
from app.matching.search import SearchOutcome, SearchReader, search_candidates
from app.providers.spotify import SpotifyError

_BATCH_SIZE = 50
_MAX_SAVED_CANDIDATES = 5
WAIT_STATES = {
    "spotify_rate_limited": "WAITING_RATE_LIMIT",
    "spotify_quota_exceeded": "WAITING_QUOTA",
}


def waiting_match():
    return (Match.status == "ERROR") & Match.error_message.in_(WAIT_STATES)


def _pending_ids(migration_id: int) -> Select[tuple[int]]:
    saved = select(Match.track_id).where(
        Match.migration_id == migration_id,
        Match.error_message.is_(None) | ~waiting_match(),
    )
    return (
        select(Track.id)
        .join(PlaylistItem, PlaylistItem.track_id == Track.id)
        .join(Playlist, Playlist.id == PlaylistItem.playlist_id)
        .where(Playlist.migration_id == migration_id, Track.id.not_in(saved))
        .distinct()
    )


def pending_count(session: Session, migration_id: int) -> int:
    return (
        session.scalar(
            select(func.count()).select_from(_pending_ids(migration_id).subquery())
        )
        or 0
    )


def _source(track: Track) -> MatchTrack:
    metadata = track.source_metadata
    version = metadata.get("version")
    explicit = metadata.get("explicit")
    return MatchTrack(
        normalize_track(
            title=track.title,
            artists=track.artists,
            duration=track.duration_ms,
            version=version if isinstance(version, str) else None,
            explicit=explicit if isinstance(explicit, bool) else None,
        ),
        album=track.album,
        isrc=track.isrc,
    )


def _save_outcome(
    session: Session, migration_id: int, track_id: int, outcome: SearchOutcome
) -> None:
    result = outcome.match
    ranked = sorted(
        result.candidates,
        key=lambda item: (item.candidate.id != result.selected_id, not item.plausible),
    )
    candidates = []
    for item in ranked[:_MAX_SAVED_CANDIDATES]:
        track = outcome.tracks_by_id[item.candidate.id]
        candidate = track.summary()
        candidate.update(
            uri=track.uri or f"spotify:track:{item.candidate.id}",
            url=track.external_urls.get("spotify")
            or f"https://open.spotify.com/track/{item.candidate.id}",
            score=item.score,
            criteria=[asdict(criterion) for criterion in item.criteria],
            reasons=item.reasons,
            auto_blockers=item.auto_blockers,
        )
        candidates.append(candidate)
    best_score = next((item.score for item in ranked if item.plausible), None)

    statement = insert(Match).values(
        migration_id=migration_id,
        track_id=track_id,
        status=result.status,
        target_track_id=result.selected_id,
        confidence=best_score,
        candidates=candidates,
        manually_selected=False,
        error_message=result.lookup_error,
        reasons=list(result.reasons),
        search_attempts=outcome.attempts,
    )
    session.execute(
        statement.on_conflict_do_update(
            index_elements=["migration_id", "track_id"],
            set_={
                field: getattr(statement.excluded, field)
                for field in (
                    "status",
                    "target_track_id",
                    "confidence",
                    "candidates",
                    "error_message",
                    "reasons",
                    "search_attempts",
                )
            },
            where=waiting_match() & Match.manually_selected.is_(False),
        )
    )


def run_matching(
    engine: Engine,
    reader: SearchReader,
    migration_id: int,
    *,
    max_attempts: int,
    thresholds: MatchThresholds,
    begin_track: Callable[[int], bool],
    write: Callable[[], AbstractContextManager[Session]],
    record_stop: Callable[[Session, SpotifyError], None],
) -> bool:
    while True:
        with Session(engine) as session:
            tracks = session.scalars(
                select(Track)
                .where(Track.id.in_(_pending_ids(migration_id)))
                .order_by(Track.id)
                .limit(_BATCH_SIZE)
            ).all()
        if not tracks:
            return True

        for track in tracks:
            if not begin_track(track.id):
                return False
            outcome = search_candidates(
                reader, _source(track), max_attempts=max_attempts, thresholds=thresholds
            )
            error = outcome.error
            should_stop = error is not None and (
                error.status_code in {401, 403, 429} or error.status_code >= 500
            )
            with write() as session:
                _save_outcome(session, migration_id, track.id, outcome)
                if error is None or error.code not in WAIT_STATES:
                    migration = session.get_one(Migration, migration_id)
                    migration.rate_limit_retried = False
                if should_stop:
                    record_stop(session, error)
            if should_stop:
                return False


def match_summary(match: Match) -> dict[str, object]:
    return {
        "status": match.status,
        "target_track_id": match.target_track_id,
        "confidence": match.confidence,
        "candidates": match.candidates,
        "manually_selected": match.manually_selected,
        "error": match.error_message,
        "reasons": match.reasons,
        "search_attempts": match.search_attempts,
    }
