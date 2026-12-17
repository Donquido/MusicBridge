"""Read-only comparison of saved matches. No provider clients or OAuth needed."""

import argparse
import json
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.database.models import Match, Migration, Playlist, PlaylistItem, Track
from app.matching.scorer import MatchStatus, canonical_isrc, classify_matches
from app.matching.search import spotify_candidate
from app.providers.spotify_search import SpotifyTrack
from app.services.matching import source_track


def _coverage(counts: Counter, fields: dict | None) -> None:
    if fields is None:
        return
    counts["present"] += 1
    counts["explicit"] += isinstance(fields.get("explicit"), bool)
    counts["content_warning"] += bool((fields.get("content_warning") or "").strip())
    code = fields.get("isrc")
    counts["isrc"] += bool((code or "").strip())
    counts["valid_isrc"] += canonical_isrc(code) is not None


def _rescore(track: Track, match: Match) -> dict | None:
    rows = match.candidates
    # Older snapshots lack the Spotify explicit field and the pre-truncation
    # count. Missing evidence cannot justify promoting a track to MATCHED.
    required = {
        "id",
        "name",
        "artists",
        "duration_ms",
        "album",
        "explicit",
        "external_ids_isrc",
        "is_playable",
    }
    if not rows or any(
        not required.issubset(row)
        or not row["id"]
        or row.get("candidate_count") != len(rows)
        for row in rows
    ):
        return None
    if len({row["id"] for row in rows}) != len(rows):
        return None
    candidates = []
    for row in rows:
        item = SpotifyTrack(
            id=row["id"],
            name=row["name"],
            duration_ms=row["duration_ms"],
            artists=[{"name": artist} for artist in row["artists"]],
            album={"name": row["album"]},
            explicit=row["explicit"],
            external_ids={"isrc": row["external_ids_isrc"]}
            if row["external_ids_isrc"]
            else None,
            is_playable=False if row.get("restriction") else row["is_playable"],
        )
        candidates.append(spotify_candidate(item, row["id"]))
    result = classify_matches(source_track(track), candidates)
    score = next(
        (x.score for x in result.candidates if x.candidate.id == result.selected_id),
        None,
    )
    if not result.selected_id:
        score = next((x.score for x in result.candidates if x.plausible), None)
    return {
        "status": result.status,
        "score": score,
        "selection_changed": result.selected_id != match.target_track_id,
        "reasons": list(result.reasons),
    }


def audit(session: Session, migration_id: int) -> dict:
    migration = session.get_one(Migration, migration_id)
    locked = migration.confirmed_import is not None or migration.phase == "IMPORTING"
    ids = (
        select(PlaylistItem.track_id)
        .join(Playlist)
        .where(Playlist.migration_id == migration_id)
    )
    rows = (
        select(Track, Match)
        .outerjoin(
            Match, (Match.track_id == Track.id) & (Match.migration_id == migration_id)
        )
        .where(Track.id.in_(ids))
        .order_by(Track.id)
    )
    coverage = {
        key: Counter(present=0, explicit=0, content_warning=0, isrc=0, valid_isrc=0)
        for key in ("collection", "full", "sqlite")
    }
    counts = Counter()
    changes = []
    incomplete = []
    for track, match in session.execute(rows.execution_options(yield_per=100)):
        counts["tracks"] += 1
        data = track.source_metadata
        fields = data.get("recording_fields")
        if fields is None:
            counts["legacy_source"] += 1
        else:
            for stage in ("collection", "full"):
                _coverage(coverage[stage], fields[stage])
        _coverage(coverage["sqlite"], {**data, "isrc": track.isrc})
        if data.get("explicit_conflict") or data.get("isrc_conflict"):
            counts["source_conflicts"] += 1
        if not match or match.status == MatchStatus.ERROR:
            counts["pending_or_error"] += 1
        elif locked or match.manually_selected or match.status == "SKIPPED":
            counts["protected"] += 1
        elif not match.candidates and match.status == MatchStatus.NOT_FOUND:
            counts["no_candidates"] += 1
        elif (result := _rescore(track, match)) is None:
            incomplete.append(match.id)
        else:
            counts["rescored"] += 1
            if (
                match.status != result["status"]
                or match.confidence != result["score"]
                or result["selection_changed"]
                or match.reasons != result["reasons"]
            ):
                changes.append(
                    {
                        "match_id": match.id,
                        "before": {
                            "status": match.status,
                            "score": match.confidence,
                            "reasons": match.reasons,
                        },
                        "after": result,
                    }
                )
    return {
        "migration_id": migration_id,
        "coverage": coverage,
        "counts": counts,
        "changes": changes,
        "incomplete_review_ids": incomplete,
    }


def compare(path: Path, migration_id: int) -> dict:
    # Copy a consistent snapshot including committed WAL pages. Block writes
    # even to the in-memory copy, and never run startup migrations or workers.
    with closing(sqlite3.connect(":memory:")) as copy:
        with closing(
            sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        ) as src:
            src.backup(copy)
        copy.execute("PRAGMA query_only=ON")
        engine = create_engine("sqlite://", creator=lambda: copy)
        try:
            with Session(engine) as session:
                return audit(session, migration_id)
        finally:
            engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("migration_id", type=int)
    args = parser.parse_args()
    print(
        json.dumps(
            compare(args.database, args.migration_id), ensure_ascii=False, indent=2
        )
    )


if __name__ == "__main__":
    main()
