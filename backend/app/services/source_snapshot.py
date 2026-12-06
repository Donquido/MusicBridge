from collections.abc import Sequence
from dataclasses import dataclass
from itertools import batched

from sqlalchemy import select
from sqlalchemy.orm import Session
from yandex_music import Track as YandexTrack

from app.database.models import Migration, Playlist, PlaylistItem, Track
from app.providers import yandex

TRACK_BATCH_SIZE = 50
YANDEX_MUSIC_URL = "https://music.yandex.ru"


@dataclass(frozen=True)
class StoredTrack:
    id: int
    available: bool | None


def _cover_url(uri: str) -> str:
    url = uri.replace("%%", "400x400")
    if url.startswith("//"):
        return f"https:{url}"
    return url if url.startswith(("https://", "http://")) else f"https://{url}"


def _apply_metadata(
    record: Track, entry: yandex.SourceEntry, full: YandexTrack | None
) -> None:
    # Inline and hydrated metadata supplement each other. Keep original strings.
    variants = [track for track in (full, entry.track) if track is not None]
    for track in reversed(variants):
        if track.title:
            record.title = track.title
        if artists := [artist.name for artist in track.artists if artist.name]:
            record.artists = artists
        if track.albums and track.albums[0].title:
            record.album = track.albums[0].title
        if track.duration_ms is not None:
            record.duration_ms = track.duration_ms
        if track.isrc:
            record.isrc = track.isrc

    metadata = dict(record.source_metadata)
    album_id = entry.album_id or next(
        (
            str(track.albums[0].id)
            for track in variants
            if track.albums and track.albums[0].id
        ),
        None,
    )
    if album_id:
        metadata["source_url"] = (
            f"{YANDEX_MUSIC_URL}/album/{album_id}/track/{record.source_id}"
        )
    else:
        metadata.setdefault(
            "source_url", f"{YANDEX_MUSIC_URL}/track/{record.source_id}"
        )
    for track in reversed(variants):
        if track.version is not None:
            metadata["version"] = track.version
        if track.explicit is not None:
            metadata["explicit"] = track.explicit
        if track.cover_uri:
            metadata["cover_url"] = _cover_url(track.cover_uri)
    record.source_metadata = metadata


def _store_tracks(
    session: Session,
    token: str,
    entries: Sequence[yandex.SourceEntry],
    seen: dict[str, StoredTrack],
) -> None:
    new_entries: dict[str, yandex.SourceEntry] = {}
    for entry in entries:
        source_id = entry.source_id
        if source_id is None:
            continue
        stored = seen.get(source_id)
        if stored is not None and (stored.available is not None or entry.track is None):
            continue
        previous = new_entries.get(source_id)
        if previous is None or (previous.track is None and entry.track is not None):
            new_entries[source_id] = entry
    if not new_entries:
        return

    full = yandex.read_source_tracks(
        token, [source_id for source_id in new_entries if source_id not in seen]
    )
    records = {
        record.source_id: record
        for record in session.scalars(
            select(Track).where(
                Track.provider == yandex.PROVIDER, Track.source_id.in_(new_entries)
            )
        )
    }
    availability = {}
    for source_id, entry in new_entries.items():
        record = records.get(source_id)
        if record is None:
            record = Track(
                provider=yandex.PROVIDER,
                source_id=source_id,
                title="",
                artists=[],
                source_metadata={},
            )
            session.add(record)
            records[source_id] = record
        track = full.get(source_id)
        _apply_metadata(record, entry, track)
        metadata = track if track is not None else entry.track
        availability[source_id] = (
            metadata.available is not False if metadata is not None else None
        )
    session.flush()
    seen.update(
        (source_id, StoredTrack(records[source_id].id, available))
        for source_id, available in availability.items()
    )


def store_collections(
    session: Session,
    migration: Migration,
    token: str,
    user_id: str,
    collections: Sequence[yandex.Collection],
) -> None:
    seen: dict[str, StoredTrack] = {}
    for collection in collections:
        source = yandex.read_source_collection(token, user_id, collection)
        playlist = Playlist(
            migration_id=migration.id,
            source_playlist_id=source.collection.id,
            name=source.collection.title,
            description=source.collection.description,
            status="FETCHED",
        )
        session.add(playlist)
        session.flush()

        # Only the current collection's source list and one hydration batch are in memory.
        for batch in batched(enumerate(source.entries), TRACK_BATCH_SIZE):
            _store_tracks(session, token, [entry for _, entry in batch], seen)
            items = []
            for position, entry in batch:
                track = (
                    seen.get(entry.source_id) if entry.source_id is not None else None
                )
                items.append(
                    PlaylistItem(
                        playlist_id=playlist.id,
                        track_id=track.id if track else None,
                        source_album_id=entry.album_id,
                        position=position,
                        added_at=entry.added_at,
                        available=bool(
                            track
                            and track.available
                            and entry.available is not False
                            and (
                                entry.track is None
                                or entry.track.available is not False
                            )
                        ),
                    )
                )
            session.add_all(items)
            session.flush()
