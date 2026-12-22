from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass
from typing import TypedDict

from sqlalchemy import Engine, Select, delete, func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from app.database.models import (
    Match,
    MatchCache,
    Migration,
    Playlist,
    PlaylistItem,
    SearchQueue,
    Track,
)
from app.matching.normalizer import normalize_track
from app.matching.scorer import (
    CandidateAssessment,
    MatchResult,
    MatchStatus,
    MatchThresholds,
    MatchTrack,
    classify_matches,
)
from app.matching.search import (
    SearchCursor,
    SearchOutcome,
    SearchReader,
    _assess,
    _queries,
    search_candidates,
    search_page,
    spotify_candidate,
)
from app.providers.spotify import RequestBudget, SpotifyError
from app.providers.spotify_search import SpotifyTrack
from app.services import match_cache
from app.services.spotify_usage import meter_spotify

BeginTrack = Callable[[Session, int, int], Migration]
_BATCH_SIZE = 50
MAX_SAVED_CANDIDATES = 5
WAIT_STATES = {
    "spotify_rate_limited": "WAITING_RATE_LIMIT",
    "spotify_quota_exceeded": "WAITING_QUOTA",
}


BUDGET_EXHAUSTED = "spotify_search_budget_exhausted"


def waiting_match():
    return (Match.status == "ERROR") & Match.error_message.in_(WAIT_STATES)


def _pending_ids(
    migration_id: int, *, include_references: bool = False
) -> Select[tuple[int]]:
    saved = select(Match.track_id).where(
        Match.migration_id == migration_id,
        Match.manually_selected
        | (
            (Match.status != "PENDING")
            & (Match.error_message.is_(None) | ~waiting_match())
        ),
    )
    if include_references:
        saved = saved.where(Match.pending_spotify_id.is_(None))
    return (
        select(Track.id)
        .join(PlaylistItem, PlaylistItem.track_id == Track.id)
        .join(Playlist, Playlist.id == PlaylistItem.playlist_id)
        .where(Playlist.migration_id == migration_id, Track.id.not_in(saved))
        .distinct()
    )


def pending_count(session: Session, migration_id: int) -> int:
    return (
        session.scalar(
            select(func.count()).select_from(
                _pending_ids(migration_id, include_references=True).subquery()
            )
        )
        or 0
    )


def source_track(track: Track) -> MatchTrack:
    metadata = track.source_metadata
    version = metadata.get("version")
    explicit = metadata.get("explicit")
    warning = metadata.get("content_warning")
    marked = isinstance(warning, str) and warning.strip().casefold() == "explicit"
    conflicts = []
    if metadata.get("explicit_conflict") or (marked and explicit is False):
        conflicts.append("explicit_conflict")
        explicit = None
    elif marked:
        explicit = True
    if metadata.get("isrc_conflict"):
        conflicts.append("source_isrc_conflict")
    return MatchTrack(
        normalize_track(
            title=track.title,
            artists=track.artists,
            duration=track.duration_ms,
            version=version if isinstance(version, str) else None,
            explicit=explicit if isinstance(explicit, bool) else None,
        ),
        album=track.album,
        isrc=track.isrc,
        conflicts=tuple(conflicts),
    )


def track_summary(track: Track) -> dict[str, object]:
    return {
        "id": track.id,
        "source_id": track.source_id,
        "title": track.title,
        "artists": track.artists,
        "album": track.album,
        "duration_ms": track.duration_ms,
        "isrc": track.isrc,
        **{
            key: value
            for key, value in track.source_metadata.items()
            if key != "recording_fields"
        },
    }


def candidate_summary(
    track: SpotifyTrack, assessment: CandidateAssessment
) -> dict[str, object]:
    track_id = assessment.candidate.id
    candidate = track.summary()
    candidate.update(
        explicit=track.explicit,
        is_playable=assessment.candidate.available,
        uri=track.uri or f"spotify:track:{track_id}",
        url=track.external_urls.get("spotify")
        or f"https://open.spotify.com/track/{track_id}",
        album=track.album.name if track.album else None,
        cover_url=track.album.images[0].url
        if track.album and track.album.images
        else None,
        versions=sorted(assessment.candidate.track.normalized.versions),
        score=assessment.score,
        criteria=[asdict(criterion) for criterion in assessment.criteria],
        reasons=assessment.reasons,
        auto_blockers=assessment.auto_blockers,
    )
    return candidate


class MatchFields(TypedDict):
    status: MatchStatus
    target_track_id: str | None
    confidence: float | None
    candidates: list[dict[str, object]]
    error_message: str | None
    reasons: list[str]
    search_attempts: int


def outcome_fields(outcome: SearchOutcome) -> MatchFields:
    result = outcome.match
    ranked = sorted(
        result.candidates,
        key=lambda item: (item.candidate.id != result.selected_id, not item.plausible),
    )
    return {
        "status": result.status,
        "target_track_id": result.selected_id,
        "confidence": next((item.score for item in ranked if item.plausible), None),
        "candidates": [
            {
                **candidate_summary(outcome.tracks_by_id[item.candidate.id], item),
                "candidate_count": len(ranked),
            }
            for item in ranked[:MAX_SAVED_CANDIDATES]
        ],
        "error_message": result.lookup_error,
        "reasons": list(result.reasons),
        "search_attempts": outcome.attempts,
    }


def _save_outcome(
    session: Session,
    migration_id: int,
    track_id: int,
    outcome: SearchOutcome,
    *,
    provisional: bool = False,
) -> Match | None:
    fields = outcome_fields(outcome)
    statement = insert(Match).values(
        migration_id=migration_id,
        track_id=track_id,
        manually_selected=False,
        **{**fields, "status": "PENDING" if provisional else fields["status"]},
    )
    return session.scalar(
        statement.on_conflict_do_update(
            index_elements=["migration_id", "track_id"],
            set_={
                **{field: statement.excluded[field] for field in fields},
                "decision_version": Match.decision_version + 1,
            },
            where=(waiting_match() | (Match.status == "PENDING"))
            & Match.manually_selected.is_(False),
        ).returning(Match)
    )


def _next_batch(
    session: Session, migration_id: int, two_pass: bool
) -> tuple[int, list[Track]]:
    pending = _pending_ids(migration_id)
    extended = select(SearchQueue.track_id).where(
        SearchQueue.migration_id == migration_id, SearchQueue.pass_number == 2
    )
    primary = pending.where(Track.id.not_in(extended)) if two_pass else pending
    query = select(Track)
    if two_pass:
        current = session.get_one(Migration, migration_id).current_track_id
        if current is not None:
            query = query.order_by((Track.id == current).desc())
    query = query.order_by(Track.id).limit(_BATCH_SIZE)
    tracks = list(session.scalars(query.where(Track.id.in_(primary))))
    if tracks or not two_pass:
        return 1, tracks
    return 2, list(
        session.scalars(query.where(Track.id.in_(pending), Track.id.in_(extended)))
    )


def _start_extended(session: Session, migration_id: int) -> bool:
    migration = session.get_one(Migration, migration_id)
    if migration.status != "MATCHING":
        return False
    if not migration.options.get("extended_started"):
        migration.options = {
            **migration.options,
            "extended_started": True,
            "extended_total": pending_count(session, migration_id),
        }
        if migration.options.get("defer_extended"):
            migration.current_track_id = None
            migration.status = "PAUSED"
            return False
    return True


@dataclass(frozen=True)
class _BatchState:
    available: set[int]
    queue: dict[int, SearchQueue]
    cached: set[str]


def _batch_state(session: Session, job: Migration, tracks: list[Track]) -> _BatchState:
    # Membership of the source snapshot is frozen during matching. Only the
    # worker advances the queue. Cache hits are rechecked under the write lock.
    ids = [track.id for track in tracks]
    available = set(
        session.scalars(
            select(PlaylistItem.track_id)
            .join(Playlist)
            .where(
                Playlist.migration_id == job.id,
                PlaylistItem.track_id.in_(ids),
                PlaylistItem.available.is_(True),
            )
        )
    )
    queue = {
        row.track_id: row
        for row in session.scalars(
            select(SearchQueue).where(
                SearchQueue.migration_id == job.id, SearchQueue.track_id.in_(ids)
            )
        )
    }
    cached = set(
        session.scalars(
            select(MatchCache.source_id).where(
                MatchCache.source_connection_id == job.source_connection_id,
                MatchCache.target_connection_id == job.target_connection_id,
                MatchCache.source_provider == tracks[0].provider,
                MatchCache.source_id.in_([track.source_id for track in tracks]),
            )
        )
    )
    return _BatchState(available, queue, cached)


def _queued_page(
    engine: Engine,
    reader: SearchReader,
    job: Migration,
    track: Track,
    batch: _BatchState,
    begin_track: BeginTrack,
    pass_number: int,
    max_attempts: int,
    thresholds: MatchThresholds,
    write: Callable[[], AbstractContextManager[Session]],
    record_stop: Callable[[Session, SpotifyError], None],
) -> bool:
    migration_id = job.id
    key = (migration_id, track.id)
    available = track.id in batch.available
    saved = batch.queue.get(track.id)
    if track.source_id in batch.cached and saved is None:
        with write() as session:
            current = begin_track(session, migration_id, track.id)
            if match_cache.reuse(session, current, track, thresholds, available):
                return True

    source = source_track(track)
    queries = _queries(source)
    initial = SearchCursor.start(queries)
    cursor = SearchCursor.model_validate(saved.cursor) if saved else initial
    spent = saved.attempts if saved else 0

    # The provider calls this immediately before each HTTP attempt, including
    # retries and OAuth replay. No transaction spans the network request.
    retried = False

    def reserve() -> None:
        nonlocal retried
        with write() as session:
            retried = begin_track(session, migration_id, track.id).rate_limit_retried
            if saved is None and budget.remaining == max_attempts:
                session.add(
                    SearchQueue(
                        migration_id=migration_id,
                        track_id=track.id,
                        pass_number=pass_number,
                        attempts=1,
                        cursor=cursor.model_dump(mode="json"),
                    )
                )
            else:
                row = session.get_one(SearchQueue, key)
                row.attempts += 1

    budget = RequestBudget(max(0, max_attempts - spent), before_attempt=reserve)
    error = None
    stop = False
    try:
        if cursor.fingerprint != initial.fingerprint:
            raise SpotifyError(409, "search_source_changed")
        if not budget.remaining:
            raise SpotifyError(409, BUDGET_EXHAUSTED)
        if not available:
            cursor.pages.clear()
            result = MatchResult(MatchStatus.UNAVAILABLE, (), reasons=("unavailable",))
        else:
            with meter_spotify(
                engine, migration_id, track_key=track.id, pass_number=pass_number
            ):
                result = search_page(
                    reader, source, queries, cursor, budget, thresholds
                )
    except SpotifyError as exc:
        error = exc
        stop = exc.status_code in {401, 403, 429} or exc.status_code >= 500
        reason = exc.code if budget.remaining else BUDGET_EXHAUSTED
        result = MatchResult(
            MatchStatus.ERROR,
            _assess(source, cursor.tracks, thresholds).candidates,
            lookup_error=reason,
        )
    attempts = max(spent, max_attempts - budget.remaining)
    provisional = bool(not error and cursor.pages and budget.remaining)
    outcome = SearchOutcome(result, cursor.tracks, attempts, error)
    with write() as session:
        # Empty queries, unavailable tracks and exhausted budgets skip reserve.
        if attempts == spent:
            retried = begin_track(session, migration_id, track.id).rate_limit_retried
        if provisional or (
            error and budget.remaining and error.code != "search_source_changed"
        ):
            row = session.get(SearchQueue, key)
            if row is None:
                row = SearchQueue(migration_id=migration_id, track_id=track.id)
                session.add(row)
            row.pass_number = pass_number if error else 2
            row.attempts = attempts
            row.cursor = cursor.model_dump(mode="json")
            row.last_error = error.code if error else None
        elif saved is not None or attempts > spent:
            session.execute(
                delete(SearchQueue).where(
                    SearchQueue.migration_id == migration_id,
                    SearchQueue.track_id == track.id,
                )
            )
        match = _save_outcome(
            session, migration_id, track.id, outcome, provisional=provisional
        )
        if (
            match is not None
            and not provisional
            and result.status == MatchStatus.MATCHED
        ):
            match_cache.remember(session, match, track, thresholds, job=job)
        if retried and (not error or error.code not in WAIT_STATES):
            session.get_one(Migration, migration_id).rate_limit_retried = False
        if error and stop:
            record_stop(session, error)
    return not stop


def run_matching(
    engine: Engine,
    reader: SearchReader,
    migration_id: int,
    *,
    max_attempts: int,
    thresholds: MatchThresholds,
    begin_track: BeginTrack,
    write: Callable[[], AbstractContextManager[Session]],
    record_stop: Callable[[Session, SpotifyError], None],
) -> bool:
    with Session(engine) as session:
        job = session.get_one(Migration, migration_id)
        two_pass = job.options.get("two_pass", False)
    while True:
        with Session(engine) as session:
            pass_number, tracks = _next_batch(session, migration_id, two_pass)
            batch = _batch_state(session, job, tracks) if two_pass and tracks else None
        if not tracks:
            return True
        if pass_number == 2:
            with write() as session:
                if not _start_extended(session, migration_id):
                    return False
        for track in tracks:
            if batch is not None:
                if not _queued_page(
                    engine,
                    reader,
                    job,
                    track,
                    batch,
                    begin_track,
                    pass_number,
                    max_attempts,
                    thresholds,
                    write,
                    record_stop,
                ):
                    return False
                continue
            with write() as session:
                begin_track(session, migration_id, track.id)
            with meter_spotify(engine, migration_id, track_key=track.id):
                outcome = search_candidates(
                    reader,
                    source_track(track),
                    max_attempts=max_attempts,
                    thresholds=thresholds,
                )
            error = outcome.error
            should_stop = error is not None and (
                error.status_code in {401, 403, 429} or error.status_code >= 500
            )
            with write() as session:
                _save_outcome(session, migration_id, track.id, outcome)
                if error is None or error.code not in WAIT_STATES:
                    migration = session.get_one(Migration, migration_id)
                    migration.rate_limit_retried = False
                if should_stop:
                    record_stop(session, error)
            if should_stop:
                return False


def match_summary(match: Match) -> dict[str, object]:
    return {
        "id": match.id,
        "status": match.status,
        "target_track_id": match.target_track_id,
        "confidence": match.confidence,
        "candidates": match.candidates,
        "manually_selected": match.manually_selected,
        "error": match.error_message,
        "reasons": match.reasons,
        "search_attempts": match.search_attempts,
        "version": match.decision_version,
        "pending_spotify_id": match.pending_spotify_id,
    }


def rescore_saved(
    track: Track, match: Match, thresholds: MatchThresholds
) -> MatchResult | None:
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
        not isinstance(row, dict)
        or not required.issubset(row)
        or not isinstance(row["artists"], list)
        or not isinstance(row["id"], str)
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
    return classify_matches(source_track(track), candidates, thresholds=thresholds)
