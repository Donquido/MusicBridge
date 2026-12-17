"""Plan history imports locally. Existing matches and import items are read-only."""

from collections import defaultdict
from datetime import datetime

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.models import Match, MatchCache, Migration, Track
from app.matching.scorer import MatchThresholds
from app.services import match_cache as cache
from app.services.matching import rescore_saved


def _confirmed(track: Track, match: Match, thresholds: MatchThresholds) -> bool:
    # Only a complete, unambiguous replay under current rules is reusable.
    try:
        result = rescore_saved(track, match, thresholds)
    except ValidationError:
        return False
    return result is not None and result.selected_id == match.target_track_id


def plan_history(
    session: Session,
    source_id: int,
    target_id: int,
    market: str,
    thresholds: MatchThresholds,
) -> tuple[dict, list[MatchCache]]:
    rows = session.execute(
        select(Migration, Match, Track)
        .join(Match, Match.migration_id == Migration.id)
        .join(Track, Track.id == Match.track_id)
        .where(
            Migration.source_connection_id == source_id,
            Migration.target_connection_id == target_id,
            Match.status == "MATCHED",
            Track.provider == "yandex",
            Migration.created_at >= cache.now() - cache.MAX_AGE,
        )
        .order_by(Migration.id, Match.id)
    )
    groups: dict[str, dict[bool, dict[str, tuple[dict, datetime]]]] = defaultdict(
        lambda: defaultdict(dict)
    )
    tracks = {}
    for job, match, track in rows:
        if job.options.get("market", "") != market or any(
            r.startswith("cache_") for r in match.reasons
        ):
            continue
        candidate = cache.selected(match)
        if not candidate:
            continue
        if not match.manually_selected and (
            match.confidence is None
            or match.confidence < thresholds.auto
            or not _confirmed(track, match, thresholds)
        ):
            continue
        groups[track.source_id][match.manually_selected][candidate["uri"]] = (
            candidate,
            job.created_at,
        )
        tracks[track.source_id] = track
    existing = {
        row.source_id: row
        for row in session.scalars(
            select(MatchCache).filter_by(
                source_connection_id=source_id,
                target_connection_id=target_id,
                market=market,
                source_provider="yandex",
                target_provider="spotify",
            )
        )
    }
    planned = []
    conflicts = 0
    evidence = []
    for sid, choices in groups.items():
        manual = True in choices
        variants = choices[manual]
        previous = existing.get(sid)
        # A newer explicit correction must not be undone by replaying old history.
        if previous and (previous.manual or not manual):
            continue
        candidates = [candidate for candidate, _ in variants.values()]
        checked_at = min(date for _, date in variants.values())
        conflicts += int(len(candidates) > 1)
        signature = cache.signature(tracks[sid])
        planned.append(
            MatchCache(
                source_connection_id=source_id,
                target_connection_id=target_id,
                source_provider="yandex",
                target_provider="spotify",
                source_id=sid,
                market=market,
                source_signature=signature,
                algorithm=cache.algorithm(thresholds),
                manual=manual,
                candidates=candidates,
                checked_at=checked_at,
            )
        )
        evidence.append((sid, signature, manual, candidates, checked_at.isoformat()))
    token = cache.digest(
        [source_id, target_id, market, cache.algorithm(thresholds), evidence]
    )
    return {
        "eligible": len(planned) - conflicts,
        "conflicts": conflicts,
        "token": token,
    }, planned
