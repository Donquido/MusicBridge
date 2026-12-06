from collections.abc import Callable
from dataclasses import dataclass
from importlib.metadata import version
from typing import Annotated

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, Field, StrictBool, TypeAdapter, ValidationError
from sqlalchemy.orm import Session

from app.api.connections import active_connection
from app.api.errors import ApiError
from app.api.spotify_auth import SpotifyReadSession, spotify_read_session
from app.database.queries import read_credentials
from app.providers import spotify, yandex

router = APIRouter(prefix="/api/diagnostics", tags=["diagnostics"])


class Artist(BaseModel):
    name: str


class Track(BaseModel):
    id: str | None = None
    name: str | None = None
    uri: str | None = None
    is_playable: bool | None = None
    artists: list[Artist] = Field(default_factory=list)
    duration_ms: int | None = None
    external_ids: dict[str, str] | None = None
    external_urls: dict[str, str] = Field(default_factory=dict)
    restrictions: dict[str, str] | None = None

    @property
    def isrc(self) -> str | None:
        return (self.external_ids or {}).get("isrc")

    def summary(self) -> dict[str, object]:
        return {
            "id": self.id,
            "name": self.name,
            "uri": self.uri,
            "artists": [artist.name for artist in self.artists],
            "duration_ms": self.duration_ms,
            "external_ids_isrc": self.isrc,
            "is_playable": self.is_playable,
            "restriction": (self.restrictions or {}).get("reason"),
            "url": self.external_urls.get("spotify"),
        }


class TrackPage(BaseModel):
    items: list[Track]


class SearchResult(BaseModel):
    tracks: TrackPage


class Playlist(BaseModel):
    id: str
    name: str
    public: bool | None = None
    external_urls: dict[str, str] = Field(default_factory=dict)


class PlaylistPage(BaseModel):
    items: list[Playlist]
    next: str | None = None


class PlaylistItem(BaseModel):
    item: Track | None


class PlaylistItems(BaseModel):
    total: int
    items: list[PlaylistItem]


@dataclass(frozen=True)
class Check:
    name: str
    http_status: int | None
    error: str | None = None
    retry_after: int | None = None


class SpotifyReadProbe:
    def __init__(self, reader: SpotifyReadSession) -> None:
        self.reader = reader
        self.checks: list[Check] = []
        self.stopped = False

    def check[T](self, name: str, operation: Callable[[], tuple[int, T]]) -> T | None:
        if self.stopped:
            return None
        try:
            status, result = operation()
        except spotify.SpotifyError as exc:
            self.checks.append(
                Check(name, exc.upstream_status, exc.code, exc.retry_after)
            )
            self.stopped = exc.status_code in {401, 429} or exc.status_code >= 500
            return None
        self.checks.append(Check(name, status))
        return result

    def get[T](
        self, name: str, path: str, params: dict[str, str], adapter: TypeAdapter[T]
    ) -> T | None:
        def read() -> tuple[int, T]:
            response = self.reader.get(path, params)
            try:
                return response.status_code, adapter.validate_json(response.content)
            except ValidationError:
                raise spotify.SpotifyError(
                    502,
                    "spotify_invalid_response",
                    upstream_status=response.status_code,
                ) from None

        return self.check(name, read)

    def search(self, source_id: str, mode: str, query: str) -> list[Track] | None:
        page = self.get(
            f"search_{mode}:{source_id}",
            "/search",
            {"q": query, "type": "track", "limit": "5"},
            TypeAdapter(SearchResult),
        )
        return page.tracks.items if page is not None else None


def _text_query(track: yandex.SampleTrack) -> str | None:
    if not track.title:
        return None
    title = track.title.replace('"', "").strip()
    if not title:
        return None
    artist = (track.artist or "").replace('"', "").strip()
    return f'track:"{title}"' + (f' artist:"{artist}"' if artist else "")


def _query_summary(
    mode: str, query: str, candidates: list[Track] | None, uris: list[str]
) -> dict[str, object]:
    if candidates is not None:
        uris.extend(
            candidate.uri
            for candidate in candidates
            if candidate.uri and candidate.uri.startswith("spotify:track:")
        )
    return {
        "mode": mode,
        "q": query,
        "candidates": [candidate.summary() for candidate in candidates]
        if candidates is not None
        else None,
    }


def _search_sample(
    probe: SpotifyReadProbe, tracks: list[yandex.SampleTrack], search_limit: int
) -> tuple[list[dict[str, object]], list[str]]:
    searches: list[dict[str, object]] = []
    uris: list[str] = []
    for track in sorted(tracks, key=lambda track: track.isrc is None)[:search_limit]:
        if probe.stopped:
            break
        queries = []
        if track.isrc:
            query = f"isrc:{track.isrc}"
            candidates = probe.search(track.source_id, "isrc", query)
            queries.append(_query_summary("isrc", query, candidates, uris))
        else:
            candidates = []

        exact_isrc = track.isrc and any(
            candidate.isrc
            and candidate.isrc.upper() == track.isrc.upper()
            and candidate.is_playable is not False
            and not candidate.restrictions
            for candidate in candidates or []
        )
        text_query = _text_query(track)
        if candidates is not None and not exact_isrc and text_query:
            matches = probe.search(track.source_id, "text", text_query)
            queries.append(_query_summary("text", text_query, matches, uris))

        searches.append({"source_id": track.source_id, "queries": queries})
    return searches, uris


def _coverage(count: int, total: int) -> dict[str, int | float | None]:
    return {"count": count, "percent": round(100 * count / total, 2) if total else None}


@router.get("/read-probe")
def read_probe(
    request: Request,
    response: Response,
    yandex_connection_id: Annotated[int, Query(gt=0)],
    spotify_connection_id: Annotated[int, Query(gt=0)],
    yandex_collection_id: Annotated[
        str, Query(pattern=r"^(?:liked_tracks|[0-9]+)$")
    ] = "liked_tracks",
    spotify_playlist_id: Annotated[
        str | None, Query(pattern=r"^[a-zA-Z0-9]+$", max_length=64)
    ] = None,
    sample_size: Annotated[int, Query(ge=1, le=100)] = 50,
    search_limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> dict[str, object]:
    """Sample source tracks and check Spotify reads without changing either library."""
    response.headers["Cache-Control"] = "no-store"
    with Session(request.app.state.database_engine) as session:
        connection = active_connection(session, yandex_connection_id)
        if connection.provider != yandex.PROVIDER:
            raise ApiError(400, "yandex_connection_required")
        token = read_credentials(connection).decode()
        user_id = connection.external_user_id
    try:
        tracks, lookup_count = yandex.sample_tracks(
            token, user_id, yandex_collection_id, sample_size
        )
    except yandex.CollectionNotFoundError:
        raise ApiError(404, "yandex_collection_not_found") from None

    with spotify_read_session(spotify_connection_id, request) as reader:
        probe = SpotifyReadProbe(reader)
        account = probe.check("profile", lambda: (200, reader.profile()))
        if account is None:
            probe.stopped = True
        playlists = probe.get(
            "playlists", "/me/playlists", {"limit": "20"}, TypeAdapter(PlaylistPage)
        )
        playlist_items = None
        if spotify_playlist_id is not None:
            playlist_items = probe.get(
                "playlist_items",
                f"/playlists/{spotify_playlist_id}/items",
                {"limit": "5"},
                TypeAdapter(PlaylistItems),
            )

        searches, uris = _search_sample(probe, tracks, search_limit)
        if playlist_items:
            uris.extend(
                entry.item.uri
                for entry in playlist_items.items
                if entry.item
                and entry.item.uri
                and entry.item.uri.startswith("spotify:track:")
            )
        checked_uris = list(dict.fromkeys(uris))[:5]
        saved = None
        if checked_uris:
            saved = probe.get(
                "library_contains",
                "/me/library/contains",
                {"uris": ",".join(checked_uris)},
                TypeAdapter(list[StrictBool]),
            )
            if saved is not None and len(saved) != len(checked_uris):
                probe.checks[-1] = Check(
                    "library_contains", 200, "spotify_invalid_response"
                )
                saved = None

    return {
        "yandex": {
            "library_version": version("yandex-music"),
            "collection_id": yandex_collection_id,
            "sample_count": len(tracks),
            "isrc_in_collection": _coverage(
                sum(bool(track.collection_isrc) for track in tracks), len(tracks)
            ),
            "metadata_lookup_count": lookup_count,
            "metadata_found_count": sum(track.metadata_found for track in tracks),
            "isrc_after_lookup": _coverage(
                sum(bool(track.isrc) for track in tracks), len(tracks)
            ),
            "tracks": tracks,
        },
        "spotify": {
            "profile": account,
            "private_playlists_first_page": [
                {
                    "id": playlist.id,
                    "name": playlist.name,
                    "url": playlist.external_urls.get("spotify"),
                }
                for playlist in playlists.items
                if playlist.public is False
            ]
            if playlists is not None
            else None,
            "playlists_has_next_page": bool(playlists.next)
            if playlists is not None
            else None,
            "playlist_preview": {
                "id": spotify_playlist_id,
                "total": playlist_items.total,
                "items": [
                    entry.item.summary() if entry.item else None
                    for entry in playlist_items.items
                ],
            }
            if playlist_items is not None
            else None,
            "searches": searches,
            "library_contains": dict(zip(checked_uris, saved, strict=True))
            if saved is not None
            else None,
            "checks": probe.checks,
            "stopped": probe.stopped,
        },
    }
