"""Draft order uses immutable source positions, never Spotify URIs as keys."""

from time import time
from typing import Literal

from fastapi import Request
from pydantic import BaseModel, ConfigDict, StrictBool, StrictInt
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.errors import ApiError
from app.api.spotify_auth import spotify_read_session
from app.database.models import ImportItem, Migration, Playlist, PlaylistItem
from app.providers.spotify import SpotifyError, WriteOutcomeUnknown
from app.services.import_plan import (
    ConfirmedImport,
    ordered_positions,
    source_playlists,
)
from app.services.playlist_filling import (
    CONTENT_CONFLICT,
    FINISHED_BATCH,
    PlaylistTarget,
    _read_content,
    playlist_items_for,
)
from app.services.spotify_usage import meter_spotify


class OrderChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["move", "undo", "reset", "discard", "apply"]
    version: StrictInt
    source: StrictInt | None = None
    to: StrictInt | None = None
    copy_likes_to_playlist: StrictBool = False
    snapshot: str | None = None
    target_id: str | None = None


def copy_enabled(job: Migration, requested: bool) -> bool:
    if job.confirmed_import:
        return ConfirmedImport.model_validate(
            job.confirmed_import
        ).plan.copy_likes_to_playlist
    if job.options.get("staged_revision"):
        return bool(job.options.get("copy_likes_to_playlist"))
    return requested


def editable(job: Migration) -> bool:
    return job.status == "COMPLETED" or (
        job.phase == "MATCHING"
        and job.status in {"PAUSED", "WAITING_QUOTA", "AWAITING_REVIEW"}
        and job.confirmed_import is None
    )


def recorded(session: Session, p: Playlist) -> list[ImportItem]:
    if not p.target_playlist_id:
        return []
    rows = list(
        session.scalars(
            select(ImportItem)
            .where(*playlist_items_for(p.migration_id, p.target_playlist_id))
            .order_by(ImportItem.target_position)
        )
    )
    if any(
        r.target_position != index or r.status not in FINISHED_BATCH
        for index, r in enumerate(rows)
    ):
        raise ApiError(409, "playlist_journal_conflict")
    return rows


def next_move(current: list[int], desired: list[int]) -> dict | None:
    # Move the next contiguous run to the first mismatch. Earlier rows stay fixed.
    for before, (old, new) in enumerate(zip(current, desired, strict=True)):
        if old == new:
            continue
        start = current.index(new)
        length = 1
        while (
            start + length < len(current)
            and current[start + length] == desired[before + length]
        ):
            length += 1
        return {"start": start, "length": length, "before": before}
    return None


def describe(session: Session, p: Playlist, positions: dict) -> dict:
    state = p.order_draft or {}
    rows = recorded(session, p)
    current = [r.source_position for r in rows]
    ranks = {i: n for n, i in enumerate(current)}
    desired = [i for i in state.get("positions", current) if i in ranks]
    for i, item in positions.items():
        item["recorded_position"] = ranks.get(i)
    return {
        "version": state.get("version", 0),
        "undo": state.get("previous") is not None,
        "changed": state.get("base") is not None,
        "pending": bool(state.get("pending")),
        "snapshot": p.fill_snapshot_id,
        "target_id": p.target_playlist_id,
        "can_apply": bool(
            p.creation_attempted_at
            and p.creation_status == "CREATED"
            and p.filled_at
            and p.fill_snapshot_id
        ),
        "move": next_move(current, desired),
        "differences": sum(a != b for a, b in zip(current, desired, strict=True)),
    }


def edit(session: Session, p: Playlist, change: OrderChange) -> None:
    state = p.order_draft or {}
    if state.get("pending"):
        raise ApiError(409, "playlist_order_pending")
    original = list(
        session.scalars(
            select(PlaylistItem.position)
            .where(PlaylistItem.playlist_id == p.id)
            .order_by(PlaylistItem.position)
        )
    )
    current = ordered_positions(p, original)
    base = state.get("base") or current
    if change.action == "move":
        if (
            change.source not in current
            or change.to is None
            or not 0 <= change.to < len(current)
        ):
            raise ApiError(400, "invalid_order_query")
        order = current.copy()
        order.remove(change.source)
        order.insert(change.to, change.source)
    elif change.action == "undo":
        order = state.get("previous") or current
    elif change.action == "discard":
        order = base
    else:
        order = original
    p.order_draft = {
        "version": change.version + 1,
        "retry_at": state.get("retry_at", 0),
        "positions": order,
        "previous": current if change.action in {"move", "reset"} else None,
        "base": base if order != base else None,
    }


def change_order(request: Request, mid: int, pid: int, change: OrderChange) -> None:
    worker = request.app.state.migration_worker
    if not worker.available:
        raise ApiError(503, "migration_schema_unavailable")
    # Serialize edits with disconnect and history deletion, without holding SQLite over HTTP.
    with request.app.state.account_lock:
        with worker.write() as session:
            p = session.get(Playlist, pid)
            if not p or p.migration_id != mid:
                raise ApiError(404, "migration_collection_not_found")
            job = session.get_one(Migration, mid)
            sources, likes = source_playlists(session, job)
            if p not in sources or not editable(job) or p.status != "FETCHED":
                raise ApiError(409, "migration_review_unavailable")
            if pid == likes and not copy_enabled(job, change.copy_likes_to_playlist):
                raise ApiError(400, "import_likes_unordered")
            state = p.order_draft or {}
            if state.get("version", 0) != change.version:
                raise ApiError(409, "playlist_order_changed")
            if change.action != "apply":
                edit(session, p, change)
                return
            preview = describe(session, p, {})
            move = preview["move"]
            if (
                not preview["can_apply"]
                or not move
                or change.snapshot != p.fill_snapshot_id
                or change.target_id != p.target_playlist_id
            ):
                raise ApiError(409, "playlist_order_changed")
            if state.get("retry_at", 0) > time():
                raise ApiError(429, "spotify_rate_limited")
            rows = recorded(session, p)
            indices = [r.source_position for r in rows]
            uris = {r.source_position: r.track_uri for r in rows}
            start, length, before = move["start"], move["length"], move["before"]
            after = (
                indices[:before]
                + indices[start : start + length]
                + indices[before:start]
                + indices[start + length :]
            )
            target = PlaylistTarget(p.id, p.target_playlist_id)
            connection = job.target_connection_id
            pending = state.get("pending", False)
            p.order_draft = {**state, "pending": True}
        original = [uris[i] for i in indices]
        expected = [uris[i] for i in after]
        uncertain = pending
        try:
            with (
                meter_spotify(worker.engine, mid, manual=True),
                spotify_read_session(connection, request) as reader,
            ):
                reader.verify_private_playlist(target.spotify_id)
                version = reader.playlist_snapshot(target.spotify_id)
                actual = _read_content(reader, target, version, lambda: True)
                if pending and actual == expected and version != change.snapshot:
                    pass
                elif actual != original or version != change.snapshot:
                    raise ApiError(409, CONTENT_CONFLICT)
                elif original != expected:
                    uncertain = True
                    try:
                        reader.reorder_playlist(
                            target.spotify_id, start, length, before, version
                        )
                    except WriteOutcomeUnknown:
                        pass
                    except SpotifyError as exc:
                        uncertain = False
                        if exc.upstream_status in (403, 404, 405):
                            raise ApiError(409, "playlist_order_unavailable") from None
                        raise
                    version = reader.playlist_snapshot(target.spotify_id)
                    actual = _read_content(reader, target, version, lambda: True)
                    if actual != expected:
                        if actual == original and version == change.snapshot:
                            uncertain = False
                            raise WriteOutcomeUnknown(502)
                        raise ApiError(409, CONTENT_CONFLICT)
        except (ApiError, SpotifyError) as exc:
            with worker.write() as session:
                p = session.get_one(Playlist, pid)
                updated = {**state, "pending": uncertain}
                if isinstance(exc, SpotifyError) and exc.status_code == 429:
                    updated["retry_at"] = time() + (exc.retry_after or 1)
                p.order_draft = updated
            raise
        with worker.write() as session:
            p = session.get_one(Playlist, pid)
            rows = recorded(session, p)
            if [
                r.source_position for r in rows
            ] != indices or p.fill_snapshot_id != change.snapshot:
                raise ApiError(409, "playlist_order_changed")
            ranks = {i: n for n, i in enumerate(after)}
            shifted = rows[before : start + length]
            for row in shifted:
                row.target_position = None
            session.flush()
            for row in shifted:
                row.target_position = ranks[row.source_position]
            p.fill_snapshot_id = version
            # Discarding the rest of a multi-step edit must preserve confirmed moves.
            applied = iter(after)
            baseline = [next(applied) if i in ranks else i for i in state["positions"]]
            p.order_draft = {
                "base": baseline if baseline != state["positions"] else None,
                "version": change.version + 1,
                "positions": state["positions"],
            }
