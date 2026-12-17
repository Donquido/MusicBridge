from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, Engine, func, select
from sqlalchemy.orm import Session
from yandex_music import Track as YandexTrack

from app.api.errors import ApiError
from app.database.models import Migration, Playlist, PlaylistItem, Track
from app.matching.scorer import canonical_isrc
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


def _recording_fields(
    record: Track, inline: YandexTrack | None, full: YandexTrack | None
) -> dict[str, Any]:
    # Track rows can be reused by later migrations. Resolve only fresh evidence.
    fields = {
        "collection": yandex.recording_fields(inline),
        "full": yandex.recording_fields(full),
    }
    metadata = dict(record.source_metadata)
    for key in ("explicit", "content_warning", "explicit_conflict", "isrc_conflict"):
        metadata.pop(key, None)
    metadata["recording_fields"] = fields
    flags: set[bool] = set()
    codes: set[str] = set()
    for data in fields.values():
        if data is None:
            continue
        if isinstance(flag := data["explicit"], bool):
            flags.add(flag)
        warning = data["content_warning"]
        if isinstance(warning, str) and warning.strip().casefold() == "explicit":
            flags.add(True)
            metadata["content_warning"] = "explicit"
        raw = data["isrc"]
        if isinstance(raw, str) and (code := canonical_isrc(raw)):
            codes.add(code)
    if len(flags) > 1:
        metadata["explicit_conflict"] = True
    elif flags:
        metadata["explicit"] = flags.pop()
    if len(codes) > 1:
        metadata["isrc_conflict"] = True
    record.isrc = next(iter(codes)) if len(codes) == 1 else None
    return metadata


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

    metadata = _recording_fields(record, entry.track, full)
    if variants:
        metadata.pop("version", None)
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
        if track.cover_uri:
            metadata["cover_url"] = _cover_url(track.cover_uri)
    record.source_metadata = metadata


def _store_tracks(
    session: Session,
    entries: Sequence[yandex.SourceEntry],
    full: dict[str, YandexTrack],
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


def _collection_plan(
    token: str, user_id: str, options: dict[str, Any]
) -> list[yandex.Collection]:
    selected = []
    if options["include_likes"]:
        selected.append(
            yandex.Collection("liked_tracks", "liked_tracks", "Мне нравится")
        )
    if options["all_playlists"] or options["playlist_ids"]:
        playlists = {
            collection.id: collection
            for collection in yandex.get_collections(token, user_id)
            if collection.kind == "playlist"
        }
        if options["all_playlists"]:
            selected.extend(playlists.values())
        else:
            for playlist_id in options["playlist_ids"]:
                if playlist_id not in playlists:
                    raise ApiError(404, "yandex_playlist_not_found")
                selected.append(playlists[playlist_id])
    if not selected:
        raise ApiError(404, "yandex_collections_not_found")
    return selected


def _encode_entry(entry: yandex.SourceEntry) -> dict[str, Any]:
    return {
        "source_id": entry.source_id,
        "album_id": entry.album_id,
        "added_at": entry.added_at.isoformat() if entry.added_at else None,
        "available": entry.available,
        "track": entry.track.to_dict() if entry.track is not None else None,
    }


def _decode_entry(values: dict[str, Any]) -> yandex.SourceEntry:
    return yandex.SourceEntry(
        values["source_id"],
        values["album_id"],
        datetime.fromisoformat(values["added_at"]) if values["added_at"] else None,
        values["available"],
        YandexTrack.de_json(values["track"], None),
    )


def _saved_tracks(
    session: Session, migration_id: int, source_ids: set[str]
) -> dict[str, StoredTrack]:
    # The first available metadata is retained. A null value means the earlier
    # lookup found nothing and a later inline track can still supplement it.
    rows = session.execute(
        select(
            Track.source_id,
            Track.id,
            func.max(PlaylistItem.source_track_available, type_=Boolean),
        )
        .join(PlaylistItem, PlaylistItem.track_id == Track.id)
        .join(Playlist, Playlist.id == PlaylistItem.playlist_id)
        .where(
            Playlist.migration_id == migration_id,
            Track.provider == yandex.PROVIDER,
            Track.source_id.in_(source_ids),
        )
        .group_by(Track.id)
    )
    return {
        source_id: StoredTrack(track_id, available)
        for source_id, track_id, available in rows
    }


def _store_batch(
    session: Session,
    playlist_id: int,
    start: int,
    entries: list[yandex.SourceEntry],
    seen: dict[str, StoredTrack],
    full: dict[str, YandexTrack],
) -> None:
    _store_tracks(session, entries, full, seen)
    for position, entry in enumerate(entries, start=start):
        track = seen.get(entry.source_id) if entry.source_id else None
        session.add(
            PlaylistItem(
                playlist_id=playlist_id,
                track_id=track.id if track else None,
                source_album_id=entry.album_id,
                source_track_available=track.available if track else None,
                position=position,
                added_at=entry.added_at,
                available=bool(
                    track
                    and track.available
                    and entry.available is not False
                    and (entry.track is None or entry.track.available is not False)
                ),
            )
        )


def run_source(
    engine: Engine,
    migration_id: int,
    token: str,
    user_id: str,
    options: dict[str, Any],
    *,
    can_run: Callable[[], bool],
    write: Callable[[], AbstractContextManager[Session]],
) -> bool:
    with Session(engine) as session:
        playlist_ids = list(
            session.scalars(
                select(Playlist.id)
                .where(Playlist.migration_id == migration_id)
                .order_by(Playlist.id)
            )
        )
    if not playlist_ids and can_run():
        plan = _collection_plan(token, user_id, options)
        with write() as session:
            playlists = [
                Playlist(
                    migration_id=migration_id,
                    source_playlist_id=collection.id,
                    name=collection.title,
                    description=collection.description,
                    source_count=collection.track_count,
                    status="PENDING",
                )
                for collection in plan
            ]
            migration = session.get_one(Migration, migration_id)
            migration.options = {
                **migration.options,
                "playlist_ids": [
                    collection.id
                    for collection in plan
                    if collection.kind == "playlist"
                ],
            }
            session.add_all(playlists)
            session.flush()
            playlist_ids = [playlist.id for playlist in playlists]

    for playlist_id in playlist_ids:
        if not can_run():
            return False
        with Session(engine) as session:
            playlist = session.get_one(Playlist, playlist_id)
            if playlist.status == "FETCHED":
                continue
            entries = playlist.source_entries
            source_id = playlist.source_playlist_id
            collection = yandex.Collection(
                source_id,
                "liked_tracks" if source_id == "liked_tracks" else "playlist",
                playlist.name,
                description=playlist.description,
                track_count=playlist.source_count,
            )
            previous_position = session.scalar(
                select(func.max(PlaylistItem.position)).where(
                    PlaylistItem.playlist_id == playlist_id
                )
            )
        if entries is None:
            if not can_run():
                return False
            source = yandex.read_source_collection(token, user_id, collection)
            entries = [_encode_entry(entry) for entry in source.entries]
            with write() as session:
                playlist = session.get_one(Playlist, playlist_id)
                playlist.name = source.collection.title
                playlist.description = source.collection.description
                playlist.source_count = len(entries)
                playlist.source_entries = entries
        start = 0 if previous_position is None else previous_position + 1
        for offset in range(start, len(entries), TRACK_BATCH_SIZE):
            batch = [
                _decode_entry(entry)
                for entry in entries[offset : offset + TRACK_BATCH_SIZE]
            ]
            source_ids = list(
                dict.fromkeys(entry.source_id for entry in batch if entry.source_id)
            )
            with Session(engine) as session:
                seen = _saved_tracks(session, migration_id, set(source_ids))
            if not can_run():
                return False
            full = yandex.read_source_tracks(
                token, [source_id for source_id in source_ids if source_id not in seen]
            )
            with write() as session:
                _store_batch(session, playlist_id, offset, batch, seen, full)
        with write() as session:
            playlist = session.get_one(Playlist, playlist_id)
            playlist.source_entries = None
            playlist.status = "FETCHED"
    return can_run()
