from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Literal

from yandex_music import Client
from yandex_music.exceptions import TimedOutError, UnauthorizedError, YandexMusicError

PROVIDER = "yandex"
REQUEST_TIMEOUT = 10


class InvalidTokenError(Exception):
    pass


class ProviderTimeoutError(Exception):
    pass


class ProviderError(Exception):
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
