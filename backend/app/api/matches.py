import re
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.connections import active_connection
from app.api.errors import ApiError
from app.api.spotify_auth import spotify_read_session
from app.database.models import ImportItem, Match, Migration, Track
from app.matching.search import search_candidates
from app.providers.spotify import SpotifyError
from app.services import match_cache
from app.services.cache_history import plan_history
from app.services.matching import (
    match_summary,
    outcome_fields,
    source_track,
    track_summary,
)
from app.services.review import (
    TRACK_ID,
    local_review,
    read_reference,
    update_decision,
    with_selected,
)
from app.services.spotify_usage import meter_spotify, record_candidate_hit

router = APIRouter(prefix="/api", tags=["matches"])
_TRACK_PATH = re.compile(
    rf"/(?:intl-[A-Za-z]{{2}}(?:-[A-Za-z]{{2}})?/)?track/({TRACK_ID})/?"
)
Nonblank = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=512)
]


class Versioned(BaseModel):
    version: int | None = Field(default=None, ge=0, strict=True)


class SelectCandidate(Versioned):
    model_config = ConfigDict(extra="forbid")

    action: Literal["select"]
    candidate_id: Nonblank | None = None
    spotify_track: Nonblank | None = None
    local_only: bool = False

    @model_validator(mode="after")
    def validate_choice(self) -> Self:
        if (self.candidate_id is None) == (self.spotify_track is None):
            raise ValueError("Choose one candidate ID or Spotify track reference")
        return self


class ReviewDecision(Versioned):
    model_config = ConfigDict(extra="forbid")

    action: Literal["skip", "reset"]


class MatchSearch(Versioned):
    model_config = ConfigDict(extra="forbid")

    query: Nonblank | None = None


class MatchSelection(BaseModel):
    versions: dict[int, int] = Field(default_factory=dict)
    match_ids: list[Annotated[int, Field(gt=0, strict=True)]] = Field(
        min_length=1, max_length=100
    )


def _track_id(reference: str) -> str:
    uri = re.fullmatch(rf"spotify:track:({TRACK_ID})", reference)
    if uri:
        return uri[1]
    try:
        url = urlsplit(reference)
    except ValueError:
        raise ApiError(400, "spotify_track_reference_required") from None
    path = _TRACK_PATH.fullmatch(url.path)
    if url.scheme == "https" and url.netloc == "open.spotify.com" and path:
        return path[1]
    raise ApiError(400, "spotify_track_reference_required")


def _match(session: Session, match_id: int) -> Match:
    match = session.get(Match, match_id)
    if match is None:
        raise ApiError(404, "match_not_found")
    return match


def _reviewable(
    session: Session, migration_id: int, *, local: bool = False
) -> Migration:
    migration = session.get(Migration, migration_id)
    if migration is None:
        raise ApiError(404, "migration_not_found")
    if local and local_review(migration):
        return migration
    if migration.status != "AWAITING_REVIEW" or migration.confirmed_import is not None:
        raise ApiError(409, "migration_review_unavailable")
    return migration


def _check_unwritten(session: Session, job: Migration, ids: list[int]) -> None:
    if job.options.get("staged_revision") and session.scalar(
        select(ImportItem.id).where(
            ImportItem.migration_id == job.id, ImportItem.match_id.in_(ids)
        )
    ):
        raise ApiError(409, "match_already_imported")


def _check_version(
    match: Match, version: int | None, *, required: bool = False
) -> None:
    if (required or version is not None) and version != match.decision_version:
        raise ApiError(409, "match_version_conflict")


def _detail(match: Match, track: Track) -> dict[str, object]:
    return {
        **match_summary(match),
        "migration_id": match.migration_id,
        "track": {
            **track_summary(track),
            "versions": sorted(source_track(track).normalized.versions),
        },
    }


@router.get("/matches/{match_id}")
def get_match(match_id: int, request: Request) -> dict[str, object]:
    with Session(request.app.state.database_engine) as session:
        match = _match(session, match_id)
        return _detail(match, session.get_one(Track, match.track_id))


@router.patch("/matches/{match_id}")
def update_match(
    match_id: int,
    decision: Annotated[
        SelectCandidate | ReviewDecision, Field(discriminator="action")
    ],
    request: Request,
) -> dict[str, object]:
    worker = request.app.state.migration_worker
    candidate = None
    reference = None
    expected = decision.version
    if isinstance(decision, SelectCandidate) and decision.spotify_track:
        reference = _track_id(decision.spotify_track)
        with Session(request.app.state.database_engine) as session:
            match = _match(session, match_id)
            job = _reviewable(session, match.migration_id, local=True)
            _check_unwritten(session, job, [match.id])
            offline = local_review(job)
            _check_version(match, expected, required=offline)
            expected = match.decision_version
            if decision.local_only and not offline:
                raise ApiError(409, "migration_review_unavailable")
            connection = job.target_connection_id
            mid = job.id
            source = source_track(session.get_one(Track, match.track_id))
        if not offline:
            settings = request.app.state.settings
            with (
                meter_spotify(worker.engine, mid, manual=True),
                spotify_read_session(connection, request) as reader,
            ):
                candidate = read_reference(
                    reader,
                    reference,
                    source,
                    settings.match_thresholds,
                    settings.match_max_search_attempts,
                )

    with worker.write() as session:
        match = _match(session, match_id)
        job = _reviewable(session, match.migration_id, local=True)
        _check_unwritten(session, job, [match.id])
        _check_version(match, expected, required=local_review(job))
        track = session.get_one(Track, match.track_id)
        if isinstance(decision, SelectCandidate):
            if candidate is not None:
                match.candidates = with_selected(match.candidates, candidate)
            else:
                candidate = next(
                    (
                        item
                        for item in match.candidates
                        if item.get("id") == (reference or decision.candidate_id)
                    ),
                    None,
                )
                if reference and candidate is None:
                    if not local_review(job):
                        raise ApiError(409, "migration_review_unavailable")
                    update_decision(match, "reset")
                    match.pending_spotify_id = reference
                    match.reasons = ["reference_pending"]
                    return _detail(match, track)
                if candidate is None:
                    raise ApiError(404, "match_candidate_not_found")
                record_candidate_hit(session, match.migration_id)
        update_decision(match, decision.action, candidate)
        if candidate is not None:
            match_cache.remember(
                session, match, track, request.app.state.settings.match_thresholds
            )
        elif decision.action == "reset":
            match_cache.forget(session, job, track)
        return _detail(match, track)


def _search_match(
    match_id: int,
    request: Request,
    query: str | None = None,
    version: int | None = None,
) -> dict[str, object]:
    with Session(request.app.state.database_engine) as session:
        match = _match(session, match_id)
        job = _reviewable(session, match.migration_id)
        _check_unwritten(session, job, [match.id])
        connection_id = job.target_connection_id
        _check_version(match, version)
        started_version = match.decision_version
        source = source_track(session.get_one(Track, match.track_id))

    settings = request.app.state.settings
    with (
        meter_spotify(
            request.app.state.database_engine, match.migration_id, manual=True
        ),
        spotify_read_session(connection_id, request) as reader,
    ):
        outcome = search_candidates(
            reader,
            source,
            max_attempts=settings.match_max_search_attempts,
            thresholds=settings.match_thresholds,
            query=query,
        )
    if outcome.error is not None:
        raise outcome.error
    fields = outcome_fields(outcome)

    with request.app.state.migration_worker.write() as session:
        match = _match(session, match_id)
        job = _reviewable(session, match.migration_id)
        _check_unwritten(session, job, [match.id])
        track = session.get_one(Track, match.track_id)
        if match.decision_version != started_version and (
            version is not None or not match.manually_selected
        ):
            raise ApiError(409, "match_version_conflict")
        match.decision_version += 1
        match_cache.observe_availability(session, job, track, fields["candidates"])
        if match.manually_selected:
            selected = next(
                (
                    candidate
                    for candidate in match.candidates
                    if match.target_track_id is not None
                    and candidate.get("id") == match.target_track_id
                ),
                None,
            )
            match.candidates = (
                with_selected(fields["candidates"], selected)
                if selected
                else fields["candidates"]
            )
            match.search_attempts = outcome.attempts
        else:
            for field, value in fields.items():
                setattr(match, field, value)
            match_cache.remember(session, match, track, settings.match_thresholds)
        return _detail(match, session.get_one(Track, match.track_id))


@router.post("/matches/{match_id}/search")
def repeat_search(
    match_id: int, request: Request, search: MatchSearch | None = None
) -> dict[str, object]:
    return _search_match(
        match_id,
        request,
        search.query if search is not None else None,
        search.version if search else None,
    )


def _selected_matches(
    session: Session,
    migration_id: int,
    selection: MatchSelection,
    *,
    local: bool = False,
) -> list[Match]:
    job = _reviewable(session, migration_id, local=local)
    ids = list(dict.fromkeys(selection.match_ids))
    _check_unwritten(session, job, ids)
    matches = {
        match.id: match
        for match in session.scalars(
            select(Match).where(Match.migration_id == migration_id, Match.id.in_(ids))
        )
    }
    if len(matches) != len(ids):
        raise ApiError(404, "match_not_found")
    for match_id in ids:
        _check_version(
            matches[match_id],
            selection.versions.get(match_id),
            required=local_review(job) or bool(selection.versions),
        )
    return [matches[match_id] for match_id in ids]


@router.post("/migrations/{migration_id}/matches/skip")
def skip_selected(
    migration_id: int, selection: MatchSelection, request: Request
) -> dict[str, object]:
    with request.app.state.migration_worker.write() as session:
        matches = _selected_matches(session, migration_id, selection, local=True)
        for match in matches:
            update_decision(match, "skip")
        return {"updated_match_ids": [match.id for match in matches]}


@router.post("/migrations/{migration_id}/matches/search")
def search_selected(
    migration_id: int, selection: MatchSelection, request: Request
) -> JSONResponse:
    with Session(request.app.state.database_engine) as session:
        ids = [
            match.id for match in _selected_matches(session, migration_id, selection)
        ]
    updated = []
    for match_id in ids:
        try:
            _search_match(match_id, request, version=selection.versions.get(match_id))
        except (SpotifyError, ApiError) as exc:
            headers = (
                exc.headers
                if isinstance(exc, ApiError)
                else (
                    {"Retry-After": str(exc.retry_after)}
                    if exc.retry_after is not None
                    else None
                )
            )
            return JSONResponse(
                {
                    "updated_match_ids": updated,
                    "failed_match_id": match_id,
                    "error": {"code": exc.code},
                },
                status_code=exc.status_code,
                headers=headers,
            )
        updated.append(match_id)
    return JSONResponse({"updated_match_ids": updated})


@router.delete("/matches/{match_id}/cache")
def clear_cache(match_id: int, request: Request) -> dict[str, object]:
    with request.app.state.migration_worker.write() as session:
        match = _match(session, match_id)
        track = session.get_one(Track, match.track_id)
        match_cache.forget(
            session, session.get_one(Migration, match.migration_id), track
        )
        return _detail(match, track)


class HistorySelection(BaseModel):
    source_connection_id: int = Field(gt=0)
    target_connection_id: int = Field(gt=0)
    market: str = Field(default="", pattern=r"^([A-Z]{2})?$")


class HistoryConfirmation(HistorySelection):
    token: str = Field(pattern=r"^[a-f0-9]{64}$")


def _history(session: Session, choice: HistorySelection, request: Request):
    source = active_connection(session, choice.source_connection_id)
    target = active_connection(session, choice.target_connection_id)
    if source.provider != "yandex" or target.provider != "spotify":
        raise ApiError(400, "migration_provider_pair_required")
    return plan_history(
        session,
        source.id,
        target.id,
        choice.market,
        request.app.state.settings.match_thresholds,
    )


@router.post("/match-cache/preview")
def preview_cache(choice: HistorySelection, request: Request) -> dict:
    with Session(request.app.state.database_engine) as session:
        return _history(session, choice, request)[0]


@router.post("/match-cache/apply")
def apply_cache(choice: HistoryConfirmation, request: Request) -> dict:
    with request.app.state.migration_worker.write() as session:
        preview, entries = _history(session, choice, request)
        if entries and preview["token"] != choice.token:
            raise ApiError(409, "cache_preview_changed")
        for entry in entries:
            session.merge(entry)
        return preview
