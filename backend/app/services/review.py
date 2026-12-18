from pydantic import ValidationError

from app.api.errors import ApiError
from app.database.models import Match, Migration
from app.matching.scorer import (
    MatchStatus,
    MatchThresholds,
    MatchTrack,
    score_candidate,
)
from app.matching.search import SearchReader, spotify_candidate
from app.providers.spotify import RequestBudget, SpotifyError
from app.providers.spotify_search import SpotifyTrack
from app.services.matching import MAX_SAVED_CANDIDATES, candidate_summary

TRACK_ID = r"[A-Za-z0-9]{22}"


def local_review(job: Migration) -> bool:
    return (
        job.phase == "MATCHING"
        and job.status in {"WAITING_QUOTA", "PAUSED"}
        and job.confirmed_import is None
    )


def update_decision(match: Match, action: str, candidate: dict | None = None) -> None:
    match.decision_version += 1
    match.pending_spotify_id = None
    match.error_message = None
    match.manually_selected = action != "reset"
    match.target_track_id = None
    match.confidence = None
    if candidate is not None:
        if candidate.get("is_playable") is False or candidate.get("restriction"):
            raise ApiError(409, "spotify_track_unavailable")
        match.status = MatchStatus.MATCHED
        match.target_track_id = candidate["id"]
        match.confidence = candidate.get("score")
        match.reasons = ["manual_selection"]
    elif action == "skip":
        match.status = "SKIPPED"
        match.reasons = ["manual_skip"]
    else:
        match.status = MatchStatus.REVIEW_REQUIRED
        match.reasons = []


def read_reference(
    reader: SearchReader,
    track_id: str,
    source: MatchTrack,
    thresholds: MatchThresholds,
    max_attempts: int,
) -> dict:
    response = reader.get(f"/tracks/{track_id}", {}, budget=RequestBudget(max_attempts))
    try:
        candidate = SpotifyTrack.model_validate_json(response.content)
    except ValidationError:
        raise SpotifyError(502, "spotify_invalid_response") from None
    if candidate.id != track_id:
        raise SpotifyError(502, "spotify_invalid_response")
    assessment = score_candidate(
        source, spotify_candidate(candidate, candidate.id), thresholds
    )
    if assessment.candidate.available is False:
        raise ApiError(409, "spotify_track_unavailable")
    return candidate_summary(candidate, assessment)


def with_selected(candidates: list[dict], selected: dict) -> list[dict]:
    others = [
        candidate for candidate in candidates if candidate.get("id") != selected["id"]
    ]
    return [selected, *others[: MAX_SAVED_CANDIDATES - 1]]
