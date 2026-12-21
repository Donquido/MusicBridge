"""Plan one explicitly confirmed portion. Keep each occurrence identified by its source position."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.errors import ApiError
from app.database.models import ImportItem, ImportPortion, Match, Migration, Playlist
from app.services.import_plan import (
    ConfirmedImport,
    ImportPlan,
    PlannedCollection,
    build_import_plan,
    ordered_positions,
    preview_token,
    summarize_import,
)
from app.services.like_sync import bind_copy
from app.services.liked_import import queue_liked_import
from app.services.match_cache import selected
from app.services.matching import WAIT_STATES
from app.services.playlist_creation import SKIPPED

CHECKPOINT = (
    "status",
    "resume_at",
    "current_track_id",
    "error_message",
    "rate_limit_retried",
)


def verify_decisions(
    session: Session, mid: int, collections: list[PlannedCollection]
) -> None:
    verified = set()
    pending = set()
    for match in session.scalars(select(Match).where(Match.migration_id == mid)):
        if match.pending_spotify_id or match.error_message in WAIT_STATES:
            pending.add(match.id)
        elif selected(match):
            verified.add(match.id)
    for collection in collections:
        for pos in collection.positions:
            if pos.match_id in pending and pos.decision != "UNAVAILABLE":
                pos.decision = "PENDING"
            elif pos.decision == "READY" and pos.match_id not in verified:
                pos.decision = "REVIEW_REQUIRED"


def draft(session: Session, job: Migration, copy: bool) -> tuple[ImportPlan, bool]:
    if (
        job.phase != "MATCHING"
        or job.status
        not in {"PAUSED", "WAITING_QUOTA", "WAITING_RATE_LIMIT", "AWAITING_REVIEW"}
        or job.confirmed_import is not None
    ):
        raise ApiError(409, "migration_invalid_transition")
    revision = job.options.get("staged_revision", 0)
    if revision and copy != job.options["copy_likes_to_playlist"]:
        raise ApiError(409, "import_plan_blocked")
    plan, connected = build_import_plan(session, job, copy_likes_to_playlist=copy)
    plan.revision = revision + 1
    verify_decisions(session, job.id, plan.collections)
    likes = set()
    previous: dict[str, list[int]] = {}
    for item in session.scalars(
        select(ImportItem)
        .where(ImportItem.migration_id == job.id)
        .order_by(ImportItem.target_position)
    ):
        if item.target_playlist_id:
            previous.setdefault(item.target_playlist_id, []).append(
                item.source_position
            )
        else:
            likes.add(item.track_uri)
    playlists = {
        p.id: p
        for p in session.scalars(
            select(Playlist).where(Playlist.migration_id == job.id)
        )
    }
    for collection in plan.collections:
        playlist = playlists[collection.playlist_id]
        ready = {
            p.source_position: p for p in collection.positions if p.decision == "READY"
        }
        for dest in collection.destinations:
            dest.source_positions = []
            if dest.kind == "liked_songs":
                seen = likes.copy()
                for index, pos in ready.items():
                    uri = f"spotify:track:{pos.target_track_id}"
                    if uri not in seen:
                        dest.source_positions.append(index)
                        seen.add(uri)
            elif playlist.creation_status != SKIPPED:
                prefix = previous.get(
                    playlist.target_playlist_id, dest.previous_positions
                )
                dest.previous_positions = prefix
                existing = set(prefix)
                order = ordered_positions(
                    playlist, [p.source_position for p in collection.positions]
                )
                dest.source_positions = [
                    i for i in order if i in ready and i not in existing
                ]
                if [i for i in order if i in existing] != prefix or (
                    playlist.order_draft or {}
                ).get("pending"):
                    raise ApiError(409, "playlist_order_unapplied")
                if prefix:
                    dest.target_id = playlist.target_playlist_id or dest.target_id
                    dest.desired_positions = [
                        i for i in order if i in existing or i in ready
                    ]
                    plan.backfill += (
                        dest.desired_positions.index(prefix[-1]) + 1 - len(prefix)
                    )
        collection.destinations = [
            d for d in collection.destinations if d.source_positions or d.reuse_snapshot
        ]
    return plan, connected


def summary(
    plan: ImportPlan, status: str, *, confirmed: bool = False, connected: bool = True
) -> dict:
    data = summarize_import(
        plan,
        preview_token(plan),
        status=status,
        confirmed=confirmed,
        connected=connected,
    )
    excluded = data["excluded"]
    remaining = {
        "search": excluded.get("PENDING", 0),
        "review": excluded.get("REVIEW_REQUIRED", 0) + excluded.get("ERROR", 0),
        "gaps": sum(
            excluded.get(k, 0) for k in ("NOT_FOUND", "SKIPPED", "UNAVAILABLE")
        ),
        "backfill": plan.backfill,
    }
    blocked = [] if connected else ["spotify_connection_unavailable"]
    deferred = remaining["search"] + remaining["review"]
    if not data["destination_items"] and (plan.revision == 1 or deferred):
        blocked.append("no_ready_items")
    for row, collection in zip(data["collections"], plan.collections, strict=True):
        row["ready_positions"] = len(
            {i for dest in collection.destinations for i in dest.source_positions}
        )
    data.update(
        revision=plan.revision,
        remaining=remaining,
        blockers=blocked,
        can_confirm=not confirmed and not blocked,
        ready_positions=sum(row["ready_positions"] for row in data["collections"]),
    )
    return data


def confirm(
    session: Session, job: Migration, copy: bool, token: str, *, busy: bool
) -> tuple[dict, bool]:
    existing = session.scalar(
        select(ImportPortion).where(
            ImportPortion.migration_id == job.id, ImportPortion.preview_token == token
        )
    )
    if existing:
        saved = ConfirmedImport.model_validate(existing.snapshot)
        status = job.status if existing.status == "IMPORTING" else existing.status
        return summary(saved.plan, status, confirmed=True), False
    if busy or session.scalar(
        select(Migration.id).where(Migration.active_slot == 1, Migration.id != job.id)
    ):
        raise ApiError(409, "migration_already_active")
    plan, connected = draft(session, job, copy)
    data = summary(plan, job.status, connected=connected)
    if token != data["preview_token"]:
        raise ApiError(409, "import_preview_changed")
    if not data["can_confirm"]:
        raise ApiError(409, "import_plan_blocked")
    snapshot = ConfirmedImport(plan=plan, preview_token=token).model_dump(mode="json")
    session.add(
        ImportPortion(
            migration_id=job.id,
            revision=plan.revision,
            preview_token=token,
            snapshot=snapshot,
            # Protect even the interval between confirmation and the first write from downgrade.
            insertions={}
            if any(
                d.desired_positions for c in plan.collections for d in c.destinations
            )
            else None,
            checkpoint={key: getattr(job, key) for key in CHECKPOINT},
            status="IMPORTING",
        )
    )
    job.options = {
        **job.options,
        "staged_revision": plan.revision,
        "copy_likes_to_playlist": copy,
    }
    job.confirmed_import = snapshot
    job.status = "READY"
    job.current_track_id = job.resume_at = job.error_message = None
    job.rate_limit_retried = False
    for collection in plan.collections:
        if any(d.kind == "private_playlist" for d in collection.destinations):
            session.get_one(Playlist, collection.playlist_id).filled_at = None
    session.flush()
    bind_copy(session, job, plan)
    queue_liked_import(session, job, plan)
    job.status = job.phase = "IMPORTING"
    data.update(confirmed=True, can_confirm=False, status=job.status)
    return data, True


def finish(session: Session, job: Migration) -> None:
    portion = session.get_one(ImportPortion, (job.id, job.options["staged_revision"]))
    portion.status = "COMPLETED"
    plan = ConfirmedImport.model_validate(portion.snapshot).plan
    # Old confirmations may have deliberately deferred interior gaps.
    if (plan.backfill and portion.insertions is None) or any(
        p.decision in {"PENDING", "REVIEW_REQUIRED", "ERROR"}
        for c in plan.collections
        for p in c.positions
    ):
        job.phase = "MATCHING"
        job.confirmed_import = None
        for key in CHECKPOINT:
            setattr(job, key, portion.checkpoint[key])
