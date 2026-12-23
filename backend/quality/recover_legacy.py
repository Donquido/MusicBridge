"""Offline recovery of legacy Explicit matches on a stopped SQLite database."""

import argparse
import hashlib
import json
import sqlite3
from collections import Counter
from pathlib import Path

from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.errors import ApiError
from app.api.explicit import _eligible, _job, _suggest
from app.database.models import ImportItem, Match, SearchQueue
from app.matching.scorer import MatchThresholds
from app.services.review import update_decision

HISTORY = "legacy_recovery"


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def blockers(track, candidates):
    first = candidates[0]
    reasons = []
    for field, value in (
        ("name", track.title),
        ("artists", track.artists),
        ("album", track.album),
    ):
        if not value or value != first.get(field):
            reasons.append(field)
    if abs(track.duration_ms - first["duration_ms"]) > 1000:
        reasons.append("duration")
    if not first.get("external_ids_isrc"):
        reasons.append("missing_spotify_isrc")
    if first.get("reasons") != ["explicit_unknown", "version_missing"]:
        reasons.append("other_reasons")
    if any(c.get("score") is None or c["score"] >= 90 for c in candidates[1:]):
        reasons.append("close_alternative")
    return reasons


def plan(session, job, exclude):
    state = job.explicit_review or {}
    if "flags" not in state:
        raise ValueError("Refresh Explicit in stage 15 first")
    rows = []
    matches = {}
    for m, t in _eligible(session, job.id):
        c = m.candidates[0]
        if "candidate_count" in c or "explicit" in c:
            continue
        evidence = state["flags"].get(t.source_id)
        if (
            not evidence
            or evidence["duration"] != t.duration_ms
            or evidence["flag"] is not True
        ):
            continue
        if _suggest(m, t, True, MatchThresholds()) != "individual":
            continue
        matches[m.id] = m
        rows.append(
            {
                "match_id": m.id,
                "version": m.decision_version,
                "source_id": t.source_id,
                "source": [t.title, t.artists, t.album, t.duration_ms],
                "target": [c["name"], c["artists"], c["album"], c["duration_ms"]],
                "spotify_id": c["id"],
                "score": c["score"],
                "isrc": c["external_ids_isrc"],
                "alternatives": [
                    (x.get("id"), x.get("score")) for x in m.candidates[1:]
                ],
                "snapshot": digest(m.candidates),
                "blockers": blockers(t, m.candidates),
            }
        )
    if exclude - matches.keys():
        raise ValueError("Excluded match is outside this report")
    counts = Counter(r["spotify_id"] for r in rows)
    counts.update(
        session.scalars(
            select(Match.target_track_id).where(
                Match.migration_id == job.id, Match.target_track_id.is_not(None)
            )
        )
    )
    selected = []
    for row in rows:
        key = row["match_id"]
        if counts[row["spotify_id"]] > 1:
            row["blockers"].append("repeated_target")
        if key in exclude:
            row["blockers"].append("excluded")
        if not row["blockers"]:
            selected.append(matches[key])
    token = digest(
        [
            job.id,
            str(job.created_at),
            job.source_connection_id,
            job.target_connection_id,
            job.status,
            rows,
        ]
    )
    return {
        "migration": job.id,
        "eligible": len(selected),
        "individual": len(rows) - len(selected),
        "token": token,
        "rows": rows,
    }, selected


def restore(session, job, history):
    saved = {r["id"]: r for r in history}
    matches = session.scalars(
        select(Match).where(Match.migration_id == job.id, Match.id.in_(saved))
    ).all()
    queued = session.scalar(
        select(SearchQueue.track_id).where(
            SearchQueue.migration_id == job.id,
            SearchQueue.track_id.in_([m.track_id for m in matches]),
        )
    )
    imported = session.scalar(
        select(ImportItem.id).where(
            ImportItem.migration_id == job.id, ImportItem.match_id.in_(saved)
        )
    )
    if len(matches) != len(history) or queued is not None or imported is not None:
        raise ValueError("Recovery group changed")
    for m in matches:
        old = saved[m.id]
        if (
            m.status != "MATCHED"
            or m.decision_version != old["version"] + 1
            or not m.manually_selected
            or m.target_track_id != old["target"]
            or m.pending_spotify_id is not None
            or m.reasons != ["manual_selection"]
            or m.track_id != old["track"]
        ):
            raise ValueError("Decision changed, cannot undo group")
        m.status = "REVIEW_REQUIRED"
        m.manually_selected = False
        m.reasons = ["explicit_unknown"]
        m.target_track_id = None
        m.confidence = old["confidence"]
        m.error_message = old["error"]
        m.decision_version += 1
    job.explicit_review = {k: v for k, v in job.explicit_review.items() if k != HISTORY}
    return {"restored": len(matches)}


def run(db: Path, mid: int, *, exclude=(), apply=None, undo=None):
    if (apply is not None and undo is not None) or (undo is not None and exclude):
        raise ValueError("Invalid combination of actions")
    write = apply is not None or undo is not None
    uri = db.resolve(strict=True).as_uri() + ("?mode=rw" if write else "?mode=ro")
    engine = create_engine("sqlite://", creator=lambda: sqlite3.connect(uri, uri=True))
    try:
        with Session(engine) as session, session.begin():
            session.execute(text("BEGIN IMMEDIATE" if write else "BEGIN"))
            if (
                session.scalar(text("select version_num from alembic_version"))
                != "0018"
            ):
                raise ValueError("Requires schema 0018")
            job = _job(session, mid)
            state = job.explicit_review or {}
            history = state.get(HISTORY)
            if history:
                token = digest([mid, history])
                if undo == token:
                    return restore(session, job, history)
                if write:
                    raise ValueError("Recovery already applied or wrong undo token")
                return {"migration": mid, "applied": len(history), "undo_token": token}
            if undo is not None:
                raise ValueError("No recovery to undo")
            report, selected = plan(session, job, set(exclude))
            if not write:
                return report
            if not selected or apply != report["token"]:
                raise ValueError("Empty or stale report, preview again")
            history = []
            for m in selected:
                history.append(
                    {
                        "id": m.id,
                        "version": m.decision_version,
                        "track": m.track_id,
                        "target": m.candidates[0]["id"],
                        "confidence": m.confidence,
                        "error": m.error_message,
                    }
                )
                update_decision(m, "select", m.candidates[0])
            job.explicit_review = {**state, HISTORY: history}
            return {
                "migration": mid,
                "applied": len(history),
                "undo_token": digest([mid, history]),
            }
    finally:
        engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("migration", type=int)
    parser.add_argument(
        "--exclude", type=int, action="append", default=[], metavar="MATCH_ID"
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--apply", metavar="PREVIEW_TOKEN")
    action.add_argument("--undo", metavar="UNDO_TOKEN")
    args = parser.parse_args()
    try:
        result = run(
            args.database,
            args.migration,
            exclude=args.exclude,
            apply=args.apply,
            undo=args.undo,
        )
    except (ValueError, ApiError, OSError) as exc:
        parser.error(str(exc))
    except SQLAlchemyError:
        parser.error("Cannot access SQLite database or incompatible schema")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
