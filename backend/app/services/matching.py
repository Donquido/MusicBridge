from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import asdict
from typing import TypedDict

from sqlalchemy import Engine, Select, func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from app.database.models import Match, Migration, Playlist, PlaylistItem, Track
from app.matching.normalizer import normalize_track
from app.matching.scorer import (
    CandidateAssessment,
    MatchStatus,
    MatchThresholds,
    MatchTrack,
)
from app.matching.search import SearchOutcome, SearchReader, search_candidates
from app.providers.spotify import SpotifyError
from app.providers.spotify_search import SpotifyTrack
from app.services.spotify_usage import meter_spotify

_BATCH_SIZE = 50
MAX_SAVED_CANDIDATES = 5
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


def source_track(track: Track) -> MatchTrack:
    metadata = track.source_metadata
    version = metadata.get("version")
    explicit = metadata.get("explicit")
    warning = metadata.get("content_warning")
    marked = isinstance(warning, str) and warning.strip().casefold() == "explicit"
    conflicts = []
    if metadata.get("explicit_conflict") or (marked and explicit is False):
        conflicts.append("explicit_conflict")
        explicit = None
    elif marked:
        explicit = True
    if metadata.get("isrc_conflict"):
        conflicts.append("source_isrc_conflict")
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
        conflicts=tuple(conflicts),
    )


def track_summary(track: Track) -> dict[str, object]:
    return {
        "id": track.id,
        "source_id": track.source_id,
        "title": track.title,
        "artists": track.artists,
        "album": track.album,
        "duration_ms": track.duration_ms,
        "isrc": track.isrc,
        **{
            key: value
            for key, value in track.source_metadata.items()
            if key != "recording_fields"
        },
    }


def candidate_summary(
    track: SpotifyTrack, assessment: CandidateAssessment
) -> dict[str, object]:
    track_id = assessment.candidate.id
    candidate = track.summary()
    candidate.update(
        explicit=track.explicit,
        is_playable=assessment.candidate.available,
        uri=track.uri or f"spotify:track:{track_id}",
        url=track.external_urls.get("spotify")
        or f"https://open.spotify.com/track/{track_id}",
        album=track.album.name if track.album else None,
        cover_url=track.album.images[0].url
        if track.album and track.album.images
        else None,
        versions=sorted(assessment.candidate.track.normalized.versions),
        score=assessment.score,
        criteria=[asdict(criterion) for criterion in assessment.criteria],
        reasons=assessment.reasons,
        auto_blockers=assessment.auto_blockers,
    )
    return candidate


class MatchFields(TypedDict):
    status: MatchStatus
    target_track_id: str | None
    confidence: float | None
    candidates: list[dict[str, object]]
    error_message: str | None
    reasons: list[str]
    search_attempts: int


def outcome_fields(outcome: SearchOutcome) -> MatchFields:
    result = outcome.match
    ranked = sorted(
        result.candidates,
        key=lambda item: (item.candidate.id != result.selected_id, not item.plausible),
    )
    return {
        "status": result.status,
        "target_track_id": result.selected_id,
        "confidence": next((item.score for item in ranked if item.plausible), None),
        "candidates": [
            {
                **candidate_summary(outcome.tracks_by_id[item.candidate.id], item),
                "candidate_count": len(ranked),
            }
            for item in ranked[:MAX_SAVED_CANDIDATES]
        ],
        "error_message": result.lookup_error,
        "reasons": list(result.reasons),
        "search_attempts": outcome.attempts,
    }


def _save_outcome(
    session: Session, migration_id: int, track_id: int, outcome: SearchOutcome
) -> None:
    fields = outcome_fields(outcome)
    statement = insert(Match).values(
        migration_id=migration_id,
        track_id=track_id,
        manually_selected=False,
        **fields,
    )
    session.execute(
        statement.on_conflict_do_update(
            index_elements=["migration_id", "track_id"],
            set_={field: statement.excluded[field] for field in fields},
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
            with meter_spotify(engine, migration_id, track_key=track.id):
                outcome = search_candidates(
                    reader,
                    source_track(track),
                    max_attempts=max_attempts,
                    thresholds=thresholds,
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
        "id": match.id,
        "status": match.status,
        "target_track_id": match.target_track_id,
        "confidence": match.confidence,
        "candidates": match.candidates,
        "manually_selected": match.manually_selected,
        "error": match.error_message,
        "reasons": match.reasons,
        "search_attempts": match.search_attempts,
    }
