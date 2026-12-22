"""Recheck explicit-only reviews without searching or changing shared tracks."""

import hashlib
import json
import re
from itertools import batched

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.connections import active_connection
from app.api.errors import ApiError
from app.api.matches import _reviewable
from app.database.models import ImportItem, Match, SearchQueue, Track
from app.database.queries import read_credentials
from app.providers import yandex
from app.services.matching import rescore_saved, source_track
from app.services.review import TRACK_ID, update_decision

router = APIRouter(prefix="/api/migrations/{mid}/explicit", tags=["matches"])


class Choice(BaseModel):
    token: str
    ids: list[int] = Field(default_factory=list)
    individual: int | None = None


def _job(session, mid):
    job = _reviewable(session, mid, local=True)
    if job.confirmed_import is not None or job.options.get("staged_revision"):
        raise ApiError(409, "migration_review_unavailable")
    return job


def _pairs(session, mid):
    return session.execute(
        select(Match, Track)
        .join(Track, Track.id == Match.track_id)
        .where(
            Match.migration_id == mid,
            Match.status == "REVIEW_REQUIRED",
            Match.manually_selected.is_(False),
            Match.pending_spotify_id.is_(None),
            Match.target_track_id.is_(None),
            Track.provider == "yandex",
            Track.id.not_in(
                select(SearchQueue.track_id).where(SearchQueue.migration_id == mid)
            ),
            Match.id.not_in(
                select(ImportItem.match_id).where(
                    ImportItem.migration_id == mid, ImportItem.match_id.is_not(None)
                )
            ),
        )
        .order_by(Match.id)
    ).all()


def _eligible(session, mid):
    return [
        (m, t)
        for m, t in _pairs(session, mid)
        if m.reasons == ["explicit_unknown"]
        and m.candidates
        and not source_track(t).conflicts
        and not isinstance(t.source_metadata.get("explicit"), bool)
        and (t.source_metadata.get("content_warning") or "").strip().lower()
        != "explicit"
    ]


def _suggest(m, t, flag, thresholds):
    c = m.candidates[0]
    if (
        not re.fullmatch(TRACK_ID, c.get("id", ""))
        or c.get("is_playable") is not True
        or c.get("restriction")
    ):
        return None
    enriched = Track(
        title=t.title,
        artists=t.artists,
        album=t.album,
        duration_ms=t.duration_ms,
        isrc=t.isrc,
        source_metadata={**t.source_metadata, "explicit": flag},
    )
    result = rescore_saved(enriched, m, thresholds)
    if result is not None:
        return (
            "full"
            if result.status == "MATCHED"
            and result.selected_id == c["id"]
            and c["explicit"] is flag
            else None
        )
    # Historical rows don't prove the size of the original candidate pool.
    scores = {x["name"]: x["score"] for x in c.get("criteria", [])}
    if (
        flag
        and "candidate_count" not in c
        and "explicit" not in c
        and c.get("versions") == ["explicit"]
        and c.get("auto_blockers") == ["explicit_unknown"]
        and (c.get("score") or 0) >= 95
        and all(scores.get(k) == 100 for k in ("title", "artists", "album"))
        and t.duration_ms
        and c.get("duration_ms")
        and abs(c["duration_ms"] - t.duration_ms) <= 2000
        and not (
            t.isrc and c.get("external_ids_isrc") and t.isrc != c["external_ids_isrc"]
        )
    ):
        return "individual"
    return None


def _preview(session, job, request):
    state = job.explicit_review or {}
    pairs = _eligible(session, job.id)
    rows = []
    known = 0
    for m, t in pairs:
        evidence = state.get("flags", {}).get(t.source_id)
        if not evidence or evidence["duration"] != t.duration_ms:
            continue
        known += 1
        flag = evidence["flag"]
        kind = _suggest(m, t, flag, request.app.state.settings.match_thresholds)
        if kind:
            c = m.candidates[0]
            rows.append(
                {
                    "id": m.id,
                    "version": m.decision_version,
                    "kind": kind,
                    "explicit": flag,
                    "source": ", ".join(t.artists) + " — " + t.title,
                    "target": ", ".join(c["artists"]) + " — " + c["name"],
                    "spotify": c["id"],
                    "album": c.get("album"),
                    "score": c.get("score"),
                }
            )
    undo = state.get("undo", [])
    token = hashlib.sha256(
        json.dumps([job.id, rows, undo], sort_keys=True).encode()
    ).hexdigest()
    return {
        "total": len(pairs),
        "known": known,
        "rows": rows,
        "undo": len(undo),
        "token": token,
    }


@router.get("")
def preview(mid: int, request: Request):
    with Session(request.app.state.migration_worker.engine) as session:
        return _preview(session, _job(session, mid), request)


@router.post("/refresh")
def refresh(mid: int, request: Request):
    with request.app.state.yandex_read_lock:
        return _refresh(mid, request)


def _refresh(mid: int, request: Request):
    worker = request.app.state.migration_worker
    with Session(worker.engine) as session:
        job = _job(session, mid)
        source = job.source_connection_id
        connection = active_connection(session, source)
        if connection.provider != yandex.PROVIDER:
            raise ApiError(409, "connection_not_found")
        token = read_credentials(connection).decode()
        wanted = {t.source_id: t.duration_ms for _, t in _eligible(session, mid)}
    flags = {}
    for batch in batched(wanted, 50):
        for key, track in yandex.read_source_tracks(token, list(batch)).items():
            fields = yandex.recording_fields(track)
            if (
                key not in batch
                or not fields
                or (
                    wanted[key]
                    and track.duration_ms
                    and abs(wanted[key] - track.duration_ms) > 2000
                )
            ):
                continue
            flag = fields["explicit"]
            if (fields["content_warning"] or "").strip().lower() == "explicit":
                if flag is False:
                    continue
                flag = True
            if isinstance(flag, bool):
                flags[key] = {"flag": flag, "duration": wanted[key]}
    with worker.write() as session:
        job = _job(session, mid)
        if job.source_connection_id != source:
            raise ApiError(409, "match_version_conflict")
        state = job.explicit_review or {}
        retained = {k: v for k, v in state.get("flags", {}).items() if k not in wanted}
        job.explicit_review = {**state, "flags": retained | flags}
        return _preview(session, job, request)


@router.post("/apply")
def apply(mid: int, choice: Choice, request: Request):
    with request.app.state.migration_worker.write() as session:
        job = _job(session, mid)
        view = _preview(session, job, request)
        ids = set(choice.ids)
        individual = choice.individual is not None
        if individual and not ids:
            ids = {choice.individual}
        allowed = {
            r["id"]
            for r in view["rows"]
            if r["kind"] == ("individual" if individual else "full")
        }
        if (
            choice.token != view["token"]
            or not ids
            or not ids <= allowed
            or (individual and choice.ids)
        ):
            raise ApiError(409, "match_version_conflict")
        undo = []
        for m in session.scalars(
            select(Match).where(Match.migration_id == mid, Match.id.in_(ids))
        ):
            undo.append(
                {
                    "id": m.id,
                    "version": m.decision_version + 1,
                    "confidence": m.confidence,
                    "error": m.error_message,
                    "target": m.candidates[0]["id"],
                }
            )
            update_decision(m, "select", m.candidates[0])
        job.explicit_review = {**job.explicit_review, "undo": undo}
        session.flush()
        return _preview(session, job, request)


@router.post("/undo")
def undo(mid: int, choice: Choice, request: Request):
    with request.app.state.migration_worker.write() as session:
        job = _job(session, mid)
        view = _preview(session, job, request)
        if choice.token != view["token"] or not view["undo"]:
            raise ApiError(409, "match_version_conflict")
        state = job.explicit_review
        saved = {r["id"]: r for r in state["undo"]}
        matches = session.scalars(
            select(Match).where(Match.migration_id == mid, Match.id.in_(saved))
        ).all()
        if len(matches) != len(saved) or session.scalar(
            select(ImportItem.id).where(ImportItem.match_id.in_(saved))
        ):
            raise ApiError(409, "match_version_conflict")
        if session.scalar(
            select(SearchQueue.track_id).where(
                SearchQueue.migration_id == mid,
                SearchQueue.track_id.in_([m.track_id for m in matches]),
            )
        ):
            raise ApiError(409, "match_version_conflict")
        for m in matches:
            row = saved[m.id]
            if (
                m.decision_version != row["version"]
                or m.target_track_id != row["target"]
                or m.status != "MATCHED"
                or not m.manually_selected
                or m.pending_spotify_id
            ):
                raise ApiError(409, "match_version_conflict")
            m.status = "REVIEW_REQUIRED"
            m.reasons = ["explicit_unknown"]
            m.manually_selected = False
            m.target_track_id = None
            m.confidence = row["confidence"]
            m.error_message = row["error"]
            m.decision_version += 1
        job.explicit_review = {**state, "undo": []}
        session.flush()
        return _preview(session, job, request)
