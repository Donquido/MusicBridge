from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Literal

from yandex_music import Client, Playlist, Track
from yandex_music.exceptions import TimedOutError, UnauthorizedError, YandexMusicError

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

    @property
    def isrc(self) -> str | None:
        return self.collection_isrc or self.lookup_isrc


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
                embedded.isrc.strip() or None if embedded and embedded.isrc else None,
                embedded.duration_ms if embedded else None,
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
                    lookup_isrc=full.isrc.strip() or None if full.isrc else None,
                    metadata_found=True,
                )
    return list(tracks.values()), len(lookup_ids)
