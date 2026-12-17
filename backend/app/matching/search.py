from dataclasses import dataclass
from hashlib import sha256
from typing import Protocol

import httpx
from pydantic import BaseModel, Field, ValidationError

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
from app.providers.spotify_search import SearchResult, SpotifyTrack, TrackPage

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


class SearchCursor(BaseModel):
    # Store indices, not search strings. Never replay a different query at a
    # saved index if source metadata or query generation has changed.
    fingerprint: str
    pages: list[tuple[int, int]]
    tracks: dict[str, SpotifyTrack] = Field(default_factory=dict)

    @classmethod
    def start(cls, queries: list[str]) -> "SearchCursor":
        return cls(
            fingerprint=sha256(repr(queries).encode()).hexdigest(),
            pages=[(i, 0) for i in range(len(queries))],
        )


def read_page(
    reader: SearchReader, query: str, offset: int, budget: RequestBudget
) -> TrackPage:
    response = reader.get(
        "/search",
        {"q": query, "type": "track", "limit": str(_PAGE_SIZE), "offset": str(offset)},
        budget=budget,
    )
    try:
        return SearchResult.model_validate_json(response.content).tracks
    except ValidationError:
        raise SpotifyError(502, "spotify_invalid_response") from None


def search_page(
    reader: SearchReader,
    source: MatchTrack,
    queries: list[str],
    cursor: SearchCursor,
    budget: RequestBudget,
    thresholds: MatchThresholds,
) -> MatchResult:
    """Consume only a completed page. An interrupted page stays at the head."""
    if cursor.pages:
        index, offset = cursor.pages[0]
        page = read_page(reader, queries[index], offset, budget)
        cursor.pages.pop(0)
        seen = {
            item.uri or f"spotify:track:{key}" for key, item in cursor.tracks.items()
        }
        for track in page.items:
            if not track.id:
                continue
            uri = track.uri or f"spotify:track:{track.id}"
            if uri not in seen:
                seen.add(uri)
                cursor.tracks.setdefault(track.id, track)
        if page.next and offset + _PAGE_SIZE <= _MAX_OFFSET:
            cursor.pages.append((index, offset + _PAGE_SIZE))
    result = _assess(source, cursor.tracks, thresholds)
    if result.status == MatchStatus.MATCHED or (
        result.status == MatchStatus.REVIEW_REQUIRED
        and (result.reasons == ("explicit_unknown",) or source.conflicts)
    ):
        cursor.pages.clear()
    return result


def search_candidates(
    reader: SearchReader,
    source: MatchTrack,
    *,
    max_attempts: int,
    thresholds: MatchThresholds,
    query: str | None = None,
) -> SearchOutcome:
    """Legacy and manual searches run all pages for a single track."""
    budget = RequestBudget(max_attempts)
    queries = [query] if query is not None else _queries(source)
    cursor = SearchCursor.start(queries)
    result = _assess(source, {}, thresholds)
    error = None
    while cursor.pages and budget.remaining > 0:
        try:
            result = search_page(reader, source, queries, cursor, budget, thresholds)
        except SpotifyError as exc:
            error = exc
            result = MatchResult(
                MatchStatus.ERROR, result.candidates, lookup_error=exc.code
            )
            break
    return SearchOutcome(result, cursor.tracks, max_attempts - budget.remaining, error)
