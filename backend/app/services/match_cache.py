"""Cross-migration recording decisions. Never store positions or negative results."""

import json
import re
from datetime import UTC, datetime, timedelta
from hashlib import sha256

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.models import Match, MatchCache, Migration, Track
from app.matching.scorer import MatchThresholds
from app.services.spotify_usage import record_mapping_hit

MAX_AGE = timedelta(days=30)


def now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def digest(value: object) -> str:
    return sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def signature(track: Track) -> str:
    metadata = track.source_metadata
    return digest(
        [
            track.title,
            track.artists,
            track.album,
            track.duration_ms,
            track.isrc,
            {
                key: metadata.get(key)
                for key in (
                    "version",
                    "explicit",
                    "content_warning",
                    "explicit_conflict",
                    "isrc_conflict",
                )
            },
        ]
    )


def algorithm(thresholds: MatchThresholds) -> str:
    # Bump when normalization, query generation or scoring rules change.
    return f"1:{thresholds.auto}:{thresholds.review}"


def key(job: Migration, track: Track) -> dict:
    return {
        "source_connection_id": job.source_connection_id,
        "target_connection_id": job.target_connection_id,
        "source_provider": track.provider,
        "source_id": track.source_id,
        "target_provider": "spotify",
        "market": job.options.get("market", ""),
    }


def usable(candidate: dict) -> bool:
    target = candidate.get("id")
    return bool(
        isinstance(target, str)
        and re.fullmatch(r"[A-Za-z0-9]{22}", target)
        and candidate.get("uri") == f"spotify:track:{target}"
        and candidate.get("is_playable") is True
        and not candidate.get("restriction")
    )


def selected(match: Match) -> dict | None:
    if match.status != "MATCHED" or match.error_message or not match.target_track_id:
        return None
    return next(
        (
            c
            for c in match.candidates
            if isinstance(c, dict)
            and c.get("id") == match.target_track_id
            and usable(c)
        ),
        None,
    )


def forget(session: Session, job: Migration, track: Track) -> None:
    row = session.get(MatchCache, key(job, track))
    if row:
        session.delete(row)


def remember(
    session: Session,
    match: Match,
    track: Track,
    thresholds: MatchThresholds,
    *,
    job: Migration | None = None,
) -> None:
    candidate = selected(match)
    if job is None:
        job = session.get_one(Migration, match.migration_id)
    if not candidate:
        # A manual selection with unconfirmed playability must not leave the
        # previous automatic choice in force for a later migration.
        if match.manually_selected and match.target_track_id:
            forget(session, job, track)
        return
    identity = key(job, track)
    row = session.get(MatchCache, identity)
    if row is None:
        row = MatchCache(**identity)
        session.add(row)
    elif row.manual and not match.manually_selected:
        return
    row.source_signature = signature(track)
    row.algorithm = algorithm(thresholds)
    row.manual = match.manually_selected
    row.candidates = [candidate]
    row.checked_at = now()


def reuse(
    session: Session,
    job: Migration,
    track: Track,
    thresholds: MatchThresholds,
    available: bool,
) -> bool:
    mid = job.id
    row = session.get(MatchCache, key(job, track))
    if row is None:
        return False
    stale = (
        not available
        or row.source_signature != signature(track)
        or row.checked_at < now() - MAX_AGE
        or not row.candidates
        or not all(usable(c) for c in row.candidates)
        or (not row.manual and row.algorithm != algorithm(thresholds))
    )
    if stale and not row.manual:
        session.delete(row)
        return False
    if not available:
        return False
    # Never overwrite an interrupted lookup or a decision local to this job.
    if session.scalar(
        select(Match.id).where(Match.migration_id == mid, Match.track_id == track.id)
    ):
        return False
    match = Match(
        migration_id=mid,
        track_id=track.id,
        candidates=row.candidates[:5],
        search_attempts=0,
    )
    if stale or len(row.candidates) != 1:
        match.status = "REVIEW_REQUIRED"
        match.reasons = ["cache_stale" if stale else "cache_conflict"]
    else:
        candidate = row.candidates[0]
        match.status = "MATCHED"
        match.target_track_id = candidate["id"]
        match.confidence = candidate.get("score")
        match.manually_selected = row.manual
        match.reasons = ["cache_manual" if row.manual else "cache_auto"]
        record_mapping_hit(session, mid)
    session.add(match)
    job.rate_limit_retried = False
    return True


def observe_availability(
    session: Session, job: Migration, track: Track, candidates: list[dict]
) -> None:
    unavailable = {
        c.get("id")
        for c in candidates
        if c.get("is_playable") is False or c.get("restriction")
    }
    if not unavailable:
        return
    row = session.get(MatchCache, key(job, track))
    if row and any(c["id"] in unavailable for c in row.candidates):
        if row.manual:
            row.candidates = [
                {**c, "is_playable": False} if c["id"] in unavailable else c
                for c in row.candidates
            ]
        else:
            session.delete(row)
            session.flush()
