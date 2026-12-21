import csv
import io
import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.models import (
    ACTIVE_MIGRATION_STATES,
    ImportItem,
    Migration,
    Playlist,
    PlaylistItem,
    Track,
)
from app.providers.spotify import PLAYLIST_ID_PATTERN
from app.services.import_plan import ConfirmedImport, PlannedPosition, plan_collections
from app.services.playlist_creation import REJECTED, SKIPPED, UNCERTAIN
from app.services.staged_import import verify_decisions

Outcome = Literal[
    "added", "already_present", "skipped", "not_found", "errors", "pending"
]
OUTCOMES = ("added", "already_present", "skipped", "not_found", "errors", "pending")
_REPORT_STATES = {
    *ACTIVE_MIGRATION_STATES,
    "CREATED",
    "AWAITING_REVIEW",
    "READY",
    "COMPLETED",
    "COMPLETED_WITH_ERRORS",
    "FAILED",
    "CANCELLED",
}


def iso_utc(value: datetime | None) -> str | None:
    return value.replace(tzinfo=UTC).isoformat() if value is not None else None


def _counts(counter: Counter) -> dict[str, int]:
    return {outcome: counter[outcome] for outcome in OUTCOMES}


def _code(value: str | None) -> str | None:
    return value if value and re.fullmatch(r"[a-z][a-z0-9_]{0,95}", value) else None


@dataclass(frozen=True)
class ImportReport:
    summary: dict
    destinations: list[dict]
    positions: list[dict]

    def export(self) -> dict:
        return {
            **{
                key: self.summary[key]
                for key in (
                    "migration_id",
                    "status",
                    "unique_source_tracks",
                    "source_positions",
                    "unidentified_source_positions",
                    "destination_positions",
                    "counts",
                )
            },
            "destinations": [
                {
                    key: item[key]
                    for key in ("playlist_id", "kind", "total_positions", "counts")
                }
                for item in self.destinations
            ],
        }

    def csv(self) -> str:
        data = self.export()
        common = {key: data[key] for key in ("migration_id", "status")}
        source_fields = (
            "unique_source_tracks",
            "source_positions",
            "unidentified_source_positions",
        )
        with io.StringIO(newline="") as output:
            writer = csv.DictWriter(
                output,
                fieldnames=[
                    "scope",
                    "migration_id",
                    "status",
                    "playlist_id",
                    "kind",
                    *source_fields,
                    "destination_positions",
                    *OUTCOMES,
                ],
            )
            writer.writeheader()
            writer.writerow(
                {
                    **common,
                    "scope": "migration",
                    **{key: data[key] for key in source_fields},
                    "destination_positions": data["destination_positions"],
                    **data["counts"],
                }
            )
            for item in data["destinations"]:
                writer.writerow(
                    {
                        **common,
                        "scope": "destination",
                        "playlist_id": item["playlist_id"],
                        "kind": item["kind"],
                        "destination_positions": item["total_positions"],
                        **item["counts"],
                    }
                )
            return output.getvalue()


def _result(
    position: PlannedPosition,
    eligible: bool,
    kind: str,
    journal: ImportItem | None,
    playlist: Playlist | None,
    cancelled: bool,
) -> tuple[Outcome, str | None]:
    decision = position.decision
    if decision == "NOT_FOUND":
        return "not_found", "not_found"
    if decision == "ERROR":
        return "errors", _code(position.error) or "match_error"
    if decision in ("UNAVAILABLE", "SKIPPED"):
        return "skipped", decision.lower()
    if journal is not None:
        if journal.status in ("SAVED", "CONFIRMED_AFTER_ATTEMPT", "IMPORTED"):
            return "added", None
        if journal.status == "REMOVED_FROM_LIBRARY":
            return "skipped", "removed_from_library"
        if journal.status == "ALREADY_SAVED":
            return "already_present", None
        if journal.error_message or journal.status in ("ERROR", "FAILED"):
            return "errors", _code(journal.error_message) or "import_error"
    if kind == "private_playlist" and playlist is not None:
        if playlist.creation_status == SKIPPED:
            return "skipped", "playlist_creation_skipped"
        if eligible and playlist.creation_status in (UNCERTAIN, REJECTED):
            return "errors", _code(playlist.creation_error) or "playlist_creation_error"
    if decision == "READY" and not eligible:
        return "skipped", "duplicate_liked_target"
    if cancelled:
        return "skipped", "migration_cancelled"
    return "pending", decision.lower() if decision != "READY" else None


def build_report(
    session: Session, migration: Migration, *, for_progress: bool = False
) -> ImportReport:
    staged = migration.options.get("staged_revision")
    portion_progress = (
        staged
        and for_progress
        and migration.phase == "IMPORTING"
        and migration.status != "COMPLETED"
    )
    saved = migration.confirmed_import if not staged or portion_progress else None
    collections = (
        ConfirmedImport.model_validate(saved).plan.collections
        if saved is not None
        else plan_collections(
            session,
            migration,
            copy_likes_to_playlist=bool(
                staged and migration.options.get("copy_likes_to_playlist")
            ),
            require_complete=False,
        )
    )
    if staged and not portion_progress:
        verify_decisions(session, migration.id, collections)
    playlists = {
        row.id: row
        for row in session.scalars(
            select(Playlist).where(Playlist.migration_id == migration.id)
        )
    }
    source_tracks = {}
    if not for_progress:
        source_tracks = dict(
            session.execute(
                select(Track.id, Track.title)
                .join(PlaylistItem, PlaylistItem.track_id == Track.id)
                .join(Playlist, Playlist.id == PlaylistItem.playlist_id)
                .where(Playlist.migration_id == migration.id)
                .distinct()
            ).all()
        )
    journal = {
        (
            item.target_playlist_id,
            item.source_position if item.target_playlist_id else item.match_id,
        ): item
        for item in session.scalars(
            select(ImportItem).where(ImportItem.migration_id == migration.id)
        )
    }

    # A later match may resolve to an already saved URI earlier in the source.
    # Keep credit on the match that was actually written.
    liked_matches = {
        item.track_uri: item.match_id
        for item in journal.values()
        if not item.target_playlist_id
    }
    destinations = []
    positions = []
    counts: Counter[Outcome] = Counter()
    unique_source_tracks = set()
    unidentified_source_positions = 0
    source_positions = 0
    for collection in collections:
        source_positions += len(collection.positions)
        for position in collection.positions:
            if position.source_track_id is None:
                unidentified_source_positions += 1
            else:
                unique_source_tracks.add(position.source_track_id)
        playlist = playlists.get(collection.playlist_id)
        target_id = playlist.target_playlist_id if playlist else None
        for destination in collection.destinations:
            is_playlist = destination.kind == "private_playlist"
            eligible_positions = set(destination.source_positions)
            if destination.reuse_snapshot and not portion_progress:
                eligible_positions.update(destination.previous_positions)
            if staged and not is_playlist and not portion_progress:
                eligible_positions = set()
                seen = set()
                for pos in collection.positions:
                    if pos.decision != "READY":
                        continue
                    uri = f"spotify:track:{pos.target_track_id}"
                    if (
                        uri not in seen
                        and liked_matches.get(uri, pos.match_id) == pos.match_id
                    ):
                        eligible_positions.add(pos.source_position)
                        seen.add(uri)
            destination_counts: Counter[Outcome] = Counter()
            for position in collection.positions:
                eligible = position.source_position in eligible_positions
                if portion_progress and not eligible:
                    continue
                entry = None
                if eligible:
                    if is_playlist and target_id:
                        entry = journal.get((target_id, position.source_position))
                    elif not is_playlist:
                        entry = journal.get((None, position.match_id))
                outcome, reason = _result(
                    position,
                    eligible,
                    destination.kind,
                    entry,
                    playlist,
                    # A cancelled import report treats unfinished positions as skipped.
                    migration.status == "CANCELLED" and not for_progress,
                )
                destination_counts[outcome] += 1
                if not for_progress:
                    positions.append(
                        {
                            "playlist_id": collection.playlist_id,
                            "destination": destination.kind,
                            "source_position": position.source_position,
                            "source_track_id": position.source_track_id,
                            "source_title": source_tracks.get(position.source_track_id),
                            "target_position": entry.target_position if entry else None,
                            "outcome": outcome,
                            "reason": reason,
                            "journal_status": entry.status
                            if entry and _code(entry.status.lower())
                            else None,
                        }
                    )
            counts.update(destination_counts)
            destinations.append(
                {
                    "playlist_id": collection.playlist_id,
                    "kind": destination.kind,
                    "name": destination.name,
                    "playlist_url": f"https://open.spotify.com/playlist/{target_id}"
                    if is_playlist
                    and target_id
                    and re.fullmatch(PLAYLIST_ID_PATTERN, target_id)
                    else None,
                    "total_positions": destination_counts.total(),
                    "counts": _counts(destination_counts),
                }
            )
    summary = {
        "migration_id": migration.id,
        "status": migration.status if migration.status in _REPORT_STATES else "UNKNOWN",
        "created_at": iso_utc(migration.created_at),
        "completed_at": iso_utc(migration.completed_at),
        "error": _code(migration.error_message),
        "unique_source_tracks": len(unique_source_tracks),
        "source_positions": source_positions,
        "unidentified_source_positions": unidentified_source_positions,
        "destination_positions": counts.total(),
        "counts": _counts(counts),
    }
    return ImportReport(summary, destinations, positions)
