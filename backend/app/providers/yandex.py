from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Literal
from urllib.parse import quote

from yandex_music import Client, Playlist, Track
from yandex_music.exceptions import TimedOutError, UnauthorizedError, YandexMusicError

from app.matching.scorer import canonical_isrc

PROVIDER = "yandex"
REQUEST_TIMEOUT = 10


class InvalidTokenError(Exception):
    pass


class ProviderTimeoutError(Exception):
    pass


class ProviderError(Exception):
    pass


class CollectionNotFoundError(Exception):
    pass


@dataclass(frozen=True)
class Account:
    external_user_id: str
    display_name: str | None


@dataclass(frozen=True)
class Collection:
    id: str
    kind: Literal["liked_tracks", "playlist"]
    title: str
    description: str | None = None
    track_count: int | None = None


@contextmanager
def _client(token: str) -> Iterator[Client]:
    try:
        yield Client(token)
    except UnauthorizedError:
        raise InvalidTokenError from None
    except TimedOutError:
        raise ProviderTimeoutError from None
    except YandexMusicError:
        raise ProviderError from None


def get_account(token: str) -> Account:
    with _client(token) as client:
        status = client.account_status(timeout=REQUEST_TIMEOUT)
    account = status.account if status else None
    if account is None or not account.uid:
        raise InvalidTokenError
    return Account(str(account.uid), account.display_name or account.login)


def get_collections(token: str, external_user_id: str) -> list[Collection]:
    with _client(token) as client:
        playlists = client.users_playlists_list(
            external_user_id, timeout=REQUEST_TIMEOUT
        )

    # The liked collection is selectable without fetching any of its tracks.
    return [
        Collection("liked_tracks", "liked_tracks", "Мне нравится"),
        *[
            Collection(
                id=str(playlist.kind),
                kind="playlist",
                title=playlist.title or f"Плейлист {playlist.kind}",
                description=playlist.description,
                track_count=playlist.track_count,
            )
            for playlist in playlists
            if playlist.kind is not None
        ],
    ]


@dataclass(frozen=True)
class SampleTrack:
    source_id: str
    title: str | None
    artist: str | None
    collection_isrc: str | None
    duration_ms: int | None = None
    lookup_isrc: str | None = None
    metadata_found: bool = False
    collection_fields: dict[str, bool | str | None] | None = None
    lookup_fields: dict[str, bool | str | None] | None = None

    @property
    def isrc(self) -> str | None:
        return self.collection_isrc or self.lookup_isrc


def recording_fields(track: Track | None) -> dict[str, bool | str | None] | None:
    """Keep unknown flags distinct from an explicit False in the SDK response."""
    if track is None:
        return None
    return {
        "explicit": track.explicit if isinstance(track.explicit, bool) else None,
        "content_warning": track.content_warning
        if isinstance(track.content_warning, str)
        else None,
        "isrc": track.isrc if isinstance(track.isrc, str) else None,
    }


def _track_id(value: str | int) -> str:
    return str(value).split(":", 1)[0]


def _artist(track: Track | None) -> str | None:
    return (
        next((artist.name for artist in track.artists if artist.name), None)
        if track
        else None
    )


def sample_tracks(
    token: str, user_id: str, collection_id: str, sample_size: int
) -> tuple[list[SampleTrack], int]:
    tracks: dict[str, SampleTrack] = {}
    with _client(token) as client:
        if collection_id == "liked_tracks":
            library = client.users_likes_tracks(user_id, timeout=REQUEST_TIMEOUT)
            if library is None:
                raise ProviderError
            entries = library.tracks
        else:
            playlist = client.users_playlists(
                collection_id, user_id, timeout=REQUEST_TIMEOUT
            )
            if not isinstance(playlist, Playlist):
                raise CollectionNotFoundError
            entries = playlist.tracks

        for entry in entries:
            if entry.id is None:
                continue
            source_id = _track_id(entry.id)
            if source_id in tracks:
                continue
            embedded = entry.track
            tracks[source_id] = SampleTrack(
                source_id,
                embedded.title if embedded else None,
                _artist(embedded),
                canonical_isrc(embedded.isrc) if embedded else None,
                embedded.duration_ms if embedded else None,
                collection_fields=recording_fields(embedded),
            )
            if len(tracks) == sample_size:
                break

        lookup_ids = [
            track.source_id for track in tracks.values() if not track.collection_isrc
        ]
        # The SDK uses POST /tracks to fetch metadata. It does not modify the library.
        for start in range(0, len(lookup_ids), 50):
            batch = lookup_ids[start : start + 50]
            full_tracks = client.tracks(
                batch, with_positions=False, timeout=REQUEST_TIMEOUT
            )
            for full in full_tracks:
                track_id = _track_id(full.id)
                if track_id not in batch:
                    continue
                track = tracks[track_id]
                tracks[track_id] = replace(
                    track,
                    title=track.title or full.title,
                    artist=track.artist or _artist(full),
                    duration_ms=track.duration_ms or full.duration_ms,
                    lookup_isrc=canonical_isrc(full.isrc),
                    lookup_fields=recording_fields(full),
                    metadata_found=True,
                )
    return list(tracks.values()), len(lookup_ids)


class IncompleteCollectionError(ProviderError):
    """The source reported more positions than it returned."""


@dataclass(frozen=True)
class SourceEntry:
    source_id: str | None
    album_id: str | None
    added_at: datetime | None
    available: bool | None
    track: Track | None


@dataclass(frozen=True)
class SourceCollection:
    collection: Collection
    entries: list[SourceEntry]


def _source_id(value: object) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    return str(value) or None


def _added_at(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        date = datetime.fromisoformat(value)
    except ValueError:
        return None
    return date.astimezone(UTC).replace(tzinfo=None) if date.tzinfo else date


def _source_entry(client: Client, value: object) -> SourceEntry:
    if not isinstance(value, dict):
        return SourceEntry(None, None, None, False, None)
    track = Track.de_json(value.get("track"), client)
    raw_id = _source_id(value.get("id")) or (_source_id(track.id) if track else None)
    album_id = _source_id(value.get("albumId", value.get("album_id")))
    if album_id is None and raw_id and ":" in raw_id:
        album_id = raw_id.split(":", 1)[1] or None
    available = value.get("available")
    return SourceEntry(
        _track_id(raw_id) if raw_id else None,
        album_id,
        _added_at(value.get("timestamp")),
        available if isinstance(available, bool) else None,
        track,
    )


def read_source_collection(
    token: str, user_id: str, collection: Collection
) -> SourceCollection:
    # The SDK model filters null entries. Use its authenticated transport here
    # to retain every position in the provider's raw track array.
    user = quote(user_id, safe="")
    with _client(token) as client:
        if collection.kind == "liked_tracks":
            data = client.request.get(
                f"{client.base_url}/users/{user}/likes/tracks",
                {"if-modified-since-revision": 0},
                timeout=REQUEST_TIMEOUT,
            )
            data = data.get("library") if isinstance(data, dict) else None
        else:
            data = client.request.get(
                f"{client.base_url}/users/{user}/playlists/{quote(collection.id, safe='')}",
                timeout=REQUEST_TIMEOUT,
            )

        if not isinstance(data, dict):
            raise ProviderError
        tracks = data.get("tracks")
        declared_count = data.get(
            "track_count", data.get("trackCount", collection.track_count)
        )
        if tracks is None and declared_count == 0:
            tracks = []
        if not isinstance(tracks, list):
            raise ProviderError
        if (
            data.get("next")
            or isinstance(declared_count, int)
            and declared_count > len(tracks)
        ):
            raise IncompleteCollectionError
        title = data.get("title")
        description = data.get("description", collection.description)
        details = replace(
            collection,
            title=title if isinstance(title, str) else collection.title,
            description=description if isinstance(description, str) else None,
            track_count=len(tracks),
        )
        return SourceCollection(
            details, [_source_entry(client, value) for value in tracks]
        )


def read_source_tracks(token: str, track_ids: list[str]) -> dict[str, Track]:
    if not track_ids:
        return {}
    with _client(token) as client:
        tracks = client.tracks(track_ids, with_positions=False, timeout=REQUEST_TIMEOUT)
    requested = set(track_ids)
    return {
        _track_id(track.id): track
        for track in tracks
        if track.id is not None and _track_id(track.id) in requested
    }
