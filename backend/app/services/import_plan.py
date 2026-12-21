from collections import Counter
from hashlib import sha256
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from app.api.errors import ApiError
from app.database.models import Connection, Match, Migration, Playlist, PlaylistItem
from app.providers.spotify import PROVIDER
from app.services import like_sync

Decision = Literal[
    "READY",
    "REVIEW_REQUIRED",
    "SKIPPED",
    "UNAVAILABLE",
    "NOT_FOUND",
    "ERROR",
    "PENDING",
]
DestinationKind = Literal["liked_songs", "private_playlist"]


class PlannedPosition(BaseModel):
    source_position: int
    source_track_id: int | None
    match_id: int | None
    decision_version: int = 0
    match_status: str | None
    manually_selected: bool
    decision: Decision
    target_track_id: str | None
    error: str | None


class Destination(BaseModel):
    reuse_snapshot: str | None = Field(default=None, exclude_if=lambda v: v is None)
    target_id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    desired_positions: list[int] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )
    previous_positions: list[int] = Field(
        default_factory=list, exclude_if=lambda value: not value
    )
    kind: DestinationKind
    name: str
    description: str | None = None
    public: Literal[False] | None = None
    source_positions: list[int] = Field(default_factory=list)


class PlannedCollection(BaseModel):
    order_version: int = Field(default=0, exclude_if=lambda v: not v)
    playlist_id: int
    source_playlist_id: str | None
    name: str
    positions: list[PlannedPosition] = Field(default_factory=list)
    destinations: list[Destination] = Field(default_factory=list)


class ImportPlan(BaseModel):
    like_summary: dict | None = Field(default=None, exclude_if=lambda v: v is None)
    revision: int = Field(default=0, exclude_if=lambda value: not value)
    backfill: int = Field(default=0, exclude_if=lambda value: not value)
    migration_id: int
    target_connection_id: int
    target_account_id: str
    copy_likes_to_playlist: bool
    collections: list[PlannedCollection]


class ConfirmedImport(BaseModel):
    preview_token: str
    plan: ImportPlan


def preview_token(plan: ImportPlan) -> str:
    return sha256(plan.model_dump_json().encode()).hexdigest()


def _decision(
    track_id: int | None,
    available: bool,
    status: str | None,
    target_track_id: str | None,
) -> Decision:
    if status == "REVIEW_REQUIRED":
        return "REVIEW_REQUIRED"
    if status == "SKIPPED":
        return "SKIPPED"
    if not available or track_id is None:
        return "UNAVAILABLE"
    if status == "MATCHED":
        return "READY" if target_track_id else "ERROR"
    if status == "NOT_FOUND":
        return "NOT_FOUND"
    if status == "UNAVAILABLE":
        return "UNAVAILABLE"
    if status == "ERROR":
        return "ERROR"
    return "PENDING"


def _positions(
    session: Session, migration_id: int, collections: dict[int, PlannedCollection]
) -> None:
    # Candidate data does not influence the confirmed import once a match is decided.
    rows = session.execute(
        select(
            PlaylistItem.playlist_id,
            PlaylistItem.position,
            PlaylistItem.track_id,
            PlaylistItem.available,
            Match.id,
            Match.decision_version,
            Match.status,
            Match.manually_selected,
            Match.target_track_id,
            Match.error_message,
        )
        .join(Playlist, Playlist.id == PlaylistItem.playlist_id)
        .outerjoin(
            Match,
            and_(
                Match.migration_id == migration_id,
                Match.track_id == PlaylistItem.track_id,
            ),
        )
        .where(
            Playlist.migration_id == migration_id,
            PlaylistItem.playlist_id.in_(collections.keys()),
        )
        .order_by(PlaylistItem.playlist_id, PlaylistItem.position)
    )
    for (
        playlist_id,
        position,
        track,
        available,
        match,
        version,
        status,
        manual,
        target,
        error,
    ) in rows:
        if playlist_id not in collections:
            continue
        decision = _decision(track, available, status, target)
        collections[playlist_id].positions.append(
            PlannedPosition(
                source_position=position,
                source_track_id=track,
                match_id=match,
                decision_version=version or 0,
                match_status=status,
                manually_selected=bool(manual),
                decision=decision,
                target_track_id=target,
                error="target_track_missing"
                if status == "MATCHED" and decision == "ERROR"
                else error,
            )
        )


def ordered_positions(playlist: Playlist, original: list[int]) -> list[int]:
    draft = playlist.order_draft or {}
    order = draft.get("positions", original)
    if sorted(order) != original:
        raise ApiError(409, "playlist_order_changed")
    return order


def _destinations(
    collection: PlannedCollection, playlist: Playlist, *, likes: bool, copy_likes: bool
) -> list[Destination]:
    ready = [
        position for position in collection.positions if position.decision == "READY"
    ]
    destinations = []
    if likes:
        by_target: dict[str, int] = {}
        for position in ready:
            assert position.target_track_id is not None
            by_target.setdefault(position.target_track_id, position.source_position)
        destinations.append(
            Destination(
                kind="liked_songs",
                name="Liked Songs",
                source_positions=list(by_target.values()),
            )
        )
    if not likes or copy_likes:
        collection.order_version = (playlist.order_draft or {}).get("version", 0)
        order = ordered_positions(
            playlist, [p.source_position for p in collection.positions]
        )
        available = {p.source_position for p in ready}
        destinations.append(
            Destination(
                kind="private_playlist",
                name=playlist.name,
                description=playlist.description,
                public=False,
                source_positions=[i for i in order if i in available],
            )
        )
    return destinations


def source_playlists(
    session: Session, migration: Migration
) -> tuple[list[Playlist], int | None]:
    playlists = session.scalars(
        select(Playlist)
        .where(Playlist.migration_id == migration.id)
        .order_by(Playlist.id)
    ).all()
    likes_id = next(
        (p.id for p in playlists if p.source_playlist_id == "liked_tracks"), None
    )
    if likes_id is None and migration.options.get("include_likes"):
        likes_id = next((p.id for p in playlists if p.source_playlist_id is None), None)
    sources = [
        p for p in playlists if p.source_playlist_id is not None or p.id == likes_id
    ]
    return sources, likes_id


OrderView = Literal["compare", "spotify"]
OrderFilter = Literal["all", "ready", "gaps", "repeats"]


def affected_positions(
    session: Session, migration_id: int, changed_track_id: int
) -> list[dict]:
    affected = session.execute(
        select(Playlist.id, Playlist.name, PlaylistItem.position)
        .join(PlaylistItem, PlaylistItem.playlist_id == Playlist.id)
        .where(
            Playlist.migration_id == migration_id,
            PlaylistItem.track_id == changed_track_id,
        )
        .order_by(Playlist.id, PlaylistItem.position)
    )
    groups = {}
    for pid, name, index in affected:
        group = groups.setdefault(
            pid,
            {"playlist_id": pid, "name": name, "count": 0, "positions": []},
        )
        group["count"] += 1
        if len(group["positions"]) < 8:
            group["positions"].append(index)
    return list(groups.values())


def order_page(
    session: Session,
    migration: Migration,
    playlist: Playlist,
    *,
    view: OrderView,
    display: OrderFilter,
    offset: int,
    limit: int,
    copy_likes: bool,
) -> tuple[dict, dict[int, dict]]:
    """Number the complete destination before filtering or slicing the source."""
    sources, likes_id = source_playlists(session, migration)
    if playlist.id not in {p.id for p in sources}:
        raise ApiError(404, "migration_collection_not_found")
    likes = playlist.id == likes_id
    collection = PlannedCollection(
        playlist_id=playlist.id,
        source_playlist_id=playlist.source_playlist_id,
        name=playlist.name,
    )
    _positions(session, migration.id, {playlist.id: collection})
    destinations = _destinations(
        collection, playlist, likes=likes, copy_likes=copy_likes
    )
    ordered = destinations[-1].kind == "private_playlist"
    if not ordered and view == "spotify":
        raise ApiError(400, "import_likes_unordered")
    target = {
        source: index for index, source in enumerate(destinations[-1].source_positions)
    }
    repeats = Counter(
        p.source_track_id for p in collection.positions if p.source_track_id is not None
    )
    visible = []
    original = [p.source_position for p in collection.positions]
    order = ordered_positions(playlist, original) if ordered else original
    ranks = {i: n for n, i in enumerate(order)}
    for pos in sorted(collection.positions, key=lambda p: ranks[p.source_position]):
        included = pos.source_position in target
        if (view == "spotify" or display == "ready") and not included:
            continue
        if display == "gaps" and included:
            continue
        if display == "repeats" and repeats[pos.source_track_id] < 2:
            continue
        visible.append(pos)
    page = {}
    for pos in visible[offset : offset + limit]:
        source = pos.source_position
        page[source] = {
            "draft_position": ranks[source],
            "target_position": target.get(source) if ordered else None,
            "decision": "DUPLICATE_LIKE"
            if pos.decision == "READY" and source not in target
            else pos.decision,
            "error": pos.error,
            "occurrences": repeats[pos.source_track_id],
        }
    return {
        "total": len(visible),
        "source_total": len(collection.positions),
        "destination_total": len(target),
        "ordered": ordered,
        "liked_total": len(destinations[0].source_positions) if likes else None,
    }, page


def plan_collections(
    session: Session,
    migration: Migration,
    *,
    copy_likes_to_playlist: bool = False,
    require_complete: bool = True,
) -> list[PlannedCollection]:
    sources, likes_id = source_playlists(session, migration)
    if require_complete and (
        not sources or any(playlist.status != "FETCHED" for playlist in sources)
    ):
        raise ApiError(409, "import_snapshot_incomplete")
    if copy_likes_to_playlist and likes_id is None:
        raise ApiError(400, "import_likes_not_selected")

    collections = {
        playlist.id: PlannedCollection(
            playlist_id=playlist.id,
            source_playlist_id=playlist.source_playlist_id,
            name=playlist.name,
        )
        for playlist in sources
    }
    _positions(session, migration.id, collections)
    for playlist in sources:
        collection = collections[playlist.id]
        collection.destinations = _destinations(
            collection,
            playlist,
            likes=playlist.id == likes_id,
            copy_likes=copy_likes_to_playlist,
        )
    return list(collections.values())


def build_import_plan(
    session: Session, migration: Migration, *, copy_likes_to_playlist: bool
) -> tuple[ImportPlan, bool]:
    account_id, connected = session.execute(
        select(
            Connection.external_user_id,
            (Connection.provider == PROVIDER)
            & (Connection.encrypted_credentials != b""),
        ).where(Connection.id == migration.target_connection_id)
    ).one()
    collections = plan_collections(
        session, migration, copy_likes_to_playlist=copy_likes_to_playlist
    )
    plan = ImportPlan(
        like_summary=migration.options.get("like_summary"),
        migration_id=migration.id,
        target_connection_id=migration.target_connection_id,
        target_account_id=account_id,
        copy_likes_to_playlist=copy_likes_to_playlist,
        collections=collections,
    )
    like_sync.plan_copy(session, migration, plan)
    return plan, connected


def summarize_import(
    plan: ImportPlan,
    token: str,
    *,
    status: str,
    confirmed: bool,
    connected: bool = True,
) -> dict[str, object]:
    counts: Counter[Decision] = Counter()
    collections = []
    for collection in plan.collections:
        local_counts = Counter(position.decision for position in collection.positions)
        counts.update(local_counts)
        collections.append(
            {
                "playlist_id": collection.playlist_id,
                "source_playlist_id": collection.source_playlist_id,
                "name": collection.name,
                "total_positions": len(collection.positions),
                "ready_positions": local_counts["READY"],
                "excluded": {
                    key: count for key, count in local_counts.items() if key != "READY"
                },
                "destinations": [
                    {
                        "kind": destination.kind,
                        "name": destination.name,
                        "description": destination.description,
                        "public": destination.public,
                        "item_count": len(destination.source_positions),
                        **(
                            {"reuse_id": destination.target_id}
                            if destination.reuse_snapshot
                            else {}
                        ),
                    }
                    for destination in collection.destinations
                ],
            }
        )
    blockers = [
        code
        for blocked, code in (
            (counts["REVIEW_REQUIRED"], "review_required"),
            (counts["PENDING"], "matching_incomplete"),
            (not connected, "spotify_connection_unavailable"),
        )
        if blocked
    ]
    return {
        "migration_id": plan.migration_id,
        **({"like_summary": plan.like_summary} if plan.like_summary else {}),
        "status": status,
        "target_connection_id": plan.target_connection_id,
        "copy_likes_to_playlist": plan.copy_likes_to_playlist,
        "preview_token": token,
        "confirmed": confirmed,
        "can_confirm": not confirmed and not blockers,
        "blockers": blockers,
        "total_positions": counts.total(),
        "ready_positions": counts["READY"],
        "excluded": {key: count for key, count in counts.items() if key != "READY"},
        "destination_items": sum(
            len(destination.source_positions)
            for collection in plan.collections
            for destination in collection.destinations
        ),
        "collections": collections,
    }
