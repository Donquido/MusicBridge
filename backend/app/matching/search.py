from collections import deque
from dataclasses import dataclass
from typing import Protocol

import httpx
from pydantic import ValidationError

from app.matching.normalizer import normalize_track
from app.matching.scorer import (
    Candidate,
    MatchResult,
    MatchStatus,
    MatchThresholds,
    MatchTrack,
    canonical_isrc,
    classify_matches,
)
from app.providers.spotify import RequestBudget, SpotifyError
from app.providers.spotify_search import SearchResult, SpotifyTrack

_PAGE_SIZE = 10
_MAX_OFFSET = 1000


class SearchReader(Protocol):
    def get(
        self, path: str, params: dict[str, str], *, budget: RequestBudget | None = None
    ) -> httpx.Response: ...


@dataclass(frozen=True)
class SearchOutcome:
    match: MatchResult
    tracks_by_id: dict[str, SpotifyTrack]
    attempts: int
    error: SpotifyError | None = None


def _filtered_query(title: str, artist: str = "", album: str = "") -> str:
    fields = [("track", title), ("artist", artist), ("album", album)]
    cleaned = [(field, value.replace('"', "").strip()) for field, value in fields]
    if not cleaned[0][1]:
        return ""
    return " ".join(f'{field}:"{value}"' for field, value in cleaned if value)


def _queries(source: MatchTrack) -> list[str]:
    track = source.normalized
    title = track.title or ""
    primary = track.primary_artist or ""
    raw_artists = track.original.artists or ()
    raw_primary = next((name.strip() for name in raw_artists if name.strip()), primary)
    alternatives = normalize_track(artists=(primary,)).artist_search_variants
    isrc = canonical_isrc(source.isrc)
    queries = [
        f"isrc:{isrc}" if isrc else "",
        _filtered_query(track.original.title or "", raw_primary),
        _filtered_query(title, primary),
        *(_filtered_query(title, alternate) for alternate in alternatives),
        _filtered_query(title, primary, source.album or ""),
        " ".join(part for part in (title, primary) if part) if title else "",
        _filtered_query(title),
    ]
    return list(dict.fromkeys(query for query in queries if query))


def spotify_candidate(track: SpotifyTrack, track_id: str) -> Candidate:
    return Candidate(
        track_id,
        MatchTrack(
            normalize_track(
                title=track.name,
                artists=[artist.name for artist in track.artists],
                duration=track.duration_ms,
                explicit=track.explicit,
            ),
            album=track.album.name if track.album else None,
            isrc=track.isrc,
        ),
        False if track.restrictions or track.is_local else track.is_playable,
    )


def _assess(
    source: MatchTrack, tracks: dict[str, SpotifyTrack], thresholds: MatchThresholds
) -> MatchResult:
    candidates = [
        spotify_candidate(track, track_id) for track_id, track in tracks.items()
    ]
    return classify_matches(source, candidates, thresholds=thresholds)


def search_candidates(
    reader: SearchReader,
    source: MatchTrack,
    *,
    max_attempts: int,
    thresholds: MatchThresholds,
    query: str | None = None,
) -> SearchOutcome:
    """Search successive variants, sharing one HTTP budget across pages and retries."""
    budget = RequestBudget(max_attempts)
    # Explore each query's first page before spending budget on more of the same query.
    queries = (query,) if query is not None else _queries(source)
    pages = deque((variant, 0) for variant in queries)
    tracks: dict[str, SpotifyTrack] = {}
    seen_uris: set[str] = set()
    assessment = _assess(source, tracks, thresholds)
    error = None
    while pages and budget.remaining > 0:
        query, offset = pages.popleft()
        try:
            response = reader.get(
                "/search",
                {
                    "q": query,
                    "type": "track",
                    "limit": str(_PAGE_SIZE),
                    "offset": str(offset),
                },
                budget=budget,
            )
            page = SearchResult.model_validate_json(response.content).tracks
        except SpotifyError as exc:
            error = exc
            break
        except ValidationError:
            error = SpotifyError(502, "spotify_invalid_response")
            break

        for track in page.items:
            if not track.id:
                continue
            uri = track.uri or f"spotify:track:{track.id}"
            if uri not in seen_uris:
                seen_uris.add(uri)
                tracks.setdefault(track.id, track)
        assessment = _assess(source, tracks, thresholds)
        if assessment.status == MatchStatus.MATCHED or (
            assessment.status == MatchStatus.REVIEW_REQUIRED
            and (assessment.reasons == ("explicit_unknown",) or source.conflicts)
        ):
            break
        if page.next and offset + _PAGE_SIZE <= _MAX_OFFSET:
            pages.append((query, offset + _PAGE_SIZE))

    if error is not None:
        assessment = MatchResult(
            MatchStatus.ERROR, assessment.candidates, lookup_error=error.code
        )
    return SearchOutcome(assessment, tracks, max_attempts - budget.remaining, error)
