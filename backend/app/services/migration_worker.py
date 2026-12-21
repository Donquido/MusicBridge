from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import Condition, Event, Lock, Thread
from time import time
from typing import Literal

import httpx
from sqlalchemy import Engine, delete, inspect, select, update
from sqlalchemy.exc import IntegrityError, NoSuchTableError
from sqlalchemy.orm import Session

from app.api.connections import active_connection
from app.api.errors import ApiError
from app.api.spotify_auth import SpotifySession
from app.config import Settings
from app.database.credentials import CredentialError
from app.database.models import (
    ACTIVE_MIGRATION_STATES,
    WAITING_PLAYLIST_RESOLUTION,
    ImportPortion,
    Match,
    Migration,
    SearchQueue,
    Track,
)
from app.database.queries import read_credentials
from app.logging_config import logger
from app.matching.search import SearchReader
from app.providers import spotify, yandex
from app.services import like_sync, match_cache, staged_import
from app.services.import_plan import ConfirmedImport
from app.services.liked_import import run_liked_import
from app.services.matching import (
    BUDGET_EXHAUSTED,
    WAIT_STATES,
    run_matching,
    source_track,
    waiting_match,
)
from app.services.playlist_creation import (
    recover_playlist_creations,
    run_playlist_creation,
)
from app.services.playlist_filling import run_playlist_filling
from app.services.review import read_reference, update_decision, with_selected
from app.services.source_snapshot import run_source
from app.services.spotify_usage import meter_spotify

Action = Literal["start", "pause", "resume", "cancel", "retry"]
RUNNING = ("FETCHING", "MATCHING", "IMPORTING")


class WorkInterrupted(Exception):
    pass


class InterruptibleReader:
    def __init__(self, reader: SearchReader, can_run: Callable[[], bool]) -> None:
        self.reader = reader
        self.can_run = can_run

    def get(
        self,
        path: str,
        params: dict[str, str],
        *,
        budget: spotify.RequestBudget | None = None,
    ) -> httpx.Response:
        if not self.can_run():
            raise WorkInterrupted
        return self.reader.get(path, params, budget=budget)


class MigrationWorker:
    def __init__(
        self,
        engine: Engine,
        settings: Settings,
        open_reader: Callable[[int], AbstractContextManager[SpotifySession]],
    ) -> None:
        self.engine = engine
        self.settings = settings
        self.open_reader = open_reader
        self._wake = Event()
        self._stop = Event()
        self._write_lock = Lock()
        self._idle = Condition(self._write_lock)
        self._executing_id: int | None = None
        self._thread = Thread(target=self._run, name="musicbridge-migration")
        self.available = False

    def start(self) -> None:
        if not Path(self.engine.url.database).is_file():
            return
        schema = inspect(self.engine)
        if not all(
            schema.has_table(name)
            for name in (
                "spotify_usage",
                "search_queue",
                "match_cache",
                "import_portions",
            )
        ):
            return
        try:
            if not {"decision_version", "pending_spotify_id"} <= {
                c["name"] for c in schema.get_columns("matches")
            }:
                return
            if "insertions" not in {
                c["name"] for c in schema.get_columns("import_portions")
            }:
                return
            columns = schema.get_columns("migrations")
            if "like_sync" not in {c["name"] for c in columns}:
                return
            import_columns = schema.get_columns("import_items")
            playlist_columns = schema.get_columns("playlists")
            if "order_draft" not in {c["name"] for c in playlist_columns}:
                return
        except NoSuchTableError:
            return
        if not {"phase", "confirmed_import"} <= {column["name"] for column in columns}:
            return
        if not {"track_uri", "batch_index", "target_position"} <= {
            column["name"] for column in import_columns
        }:
            return
        if not {"creation_status", "filled_at", "fill_snapshot_id"} <= {
            column["name"] for column in playlist_columns
        }:
            return
        with self.write() as session:
            recover_playlist_creations(session)
            resumable = session.scalars(
                update(Migration)
                .where(Migration.status.in_(RUNNING))
                .values(status="PAUSED")
                .returning(Migration)
            )
            for migration in resumable:
                self._log_status(migration)
        self.available = True
        self._thread.start()

    def close(self) -> None:
        if self.available:
            self._stop.set()
            self._wake.set()
            self._thread.join()

    @contextmanager
    def write(self) -> Iterator[Session]:
        with self._write_lock, Session(self.engine) as session, session.begin():
            yield session

    @staticmethod
    def _log_status(migration: Migration) -> None:
        logger.info(
            "migration_status_changed",
            extra={
                "migration_id": migration.id,
                "phase": migration.phase,
                "status": migration.status,
            },
        )

    def command(self, migration_id: int, action: Action) -> None:
        if not self.available:
            raise ApiError(503, "migration_schema_unavailable")
        try:
            with self.write() as session:
                migration = session.get(Migration, migration_id)
                if migration is None:
                    raise ApiError(404, "migration_not_found")
                previous = migration.status
                self._transition(session, migration, action)
                session.flush()
                if migration.status != previous:
                    self._log_status(migration)
        except IntegrityError:
            raise ApiError(409, "migration_already_active") from None
        self.wake()

    def enable_two_pass(self, migration_id: int, defer_extended: bool) -> None:
        # A legacy worker may still be unwinding after the pause. Never run two
        # scheduling policies for the same in-flight request.
        if not self.available:
            raise ApiError(503, "migration_schema_unavailable")
        with self.write() as session:
            migration = session.get(Migration, migration_id)
            if migration is None:
                raise ApiError(404, "migration_not_found")
            if migration.options.get("two_pass"):
                return
            if (
                self._executing_id == migration_id
                or migration.phase != "MATCHING"
                or migration.status
                not in {"PAUSED", "WAITING_RATE_LIMIT", "WAITING_QUOTA"}
                or migration.confirmed_import is not None
            ):
                raise ApiError(409, "migration_invalid_transition")
            migration.options = {
                **migration.options,
                "two_pass": True,
                "defer_extended": defer_extended,
            }
            current = migration.current_track_id
            if current is not None and not session.scalar(
                select(Match.id).where(
                    Match.migration_id == migration_id, Match.track_id == current
                )
            ):
                session.add(
                    Match(
                        migration_id=migration_id,
                        track_id=current,
                        status="REVIEW_REQUIRED",
                        reasons=["legacy_cursor_missing"],
                    )
                )
            session.execute(
                update(Match)
                .where(
                    Match.migration_id == migration_id,
                    waiting_match(),
                    Match.manually_selected.is_(False),
                )
                .values(
                    status="REVIEW_REQUIRED",
                    decision_version=Match.decision_version + 1,
                    error_message=None,
                    reasons=["legacy_cursor_missing"],
                )
            )
        self.wake()

    def wait_for_migrations(self, migration_ids: set[int]) -> None:
        with self._idle:
            self._idle.wait_for(lambda: self._executing_id not in migration_ids)

    @property
    def executing(self) -> bool:
        return self._executing_id is not None

    def wake(self) -> None:
        self._wake.set()

    @staticmethod
    def _transition(session: Session, migration: Migration, action: Action) -> None:
        state = migration.status
        if (
            action == "pause"
            and state in ACTIVE_MIGRATION_STATES
            and state not in ("PAUSED", WAITING_PLAYLIST_RESOLUTION)
        ):
            migration.status = "PAUSED"
            return
        if action == "cancel" and state in (
            *ACTIVE_MIGRATION_STATES,
            "CREATED",
            "FAILED",
            "AWAITING_REVIEW",
            "READY",
        ):
            if migration.phase == "IMPORTING" and migration.options.get(
                "staged_revision"
            ):
                session.get_one(
                    ImportPortion, (migration.id, migration.options["staged_revision"])
                ).status = "CANCELLED"
            migration.status = "CANCELLED"
            migration.resume_at = None
            migration.current_track_id = None
            return
        if action == "start" and state in (*RUNNING, "AWAITING_REVIEW"):
            return
        starts = (
            (action == "start" and state == "CREATED")
            or (
                action == "resume"
                and state in ("PAUSED", "WAITING_RATE_LIMIT", "WAITING_QUOTA")
            )
            or (action == "retry" and state in ("FAILED", "AWAITING_REVIEW"))
        )
        if not starts:
            raise ApiError(409, "migration_invalid_transition")
        delay = migration.resume_at - time() if migration.resume_at is not None else 0
        if delay > 0:
            raise ApiError(
                409,
                "migration_waiting",
                headers={
                    "Retry-After": str(
                        max(1, int(migration.resume_at - time() + 0.999))
                    ),
                },
            )
        if action == "retry" and migration.phase == "MATCHING":
            removed = session.execute(
                delete(Match).where(
                    Match.migration_id == migration.id,
                    Match.status == "ERROR",
                    Match.error_message.is_(None)
                    | Match.error_message.not_in(
                        [BUDGET_EXHAUSTED, "search_source_changed"]
                    ),
                    Match.manually_selected.is_(False),
                )
            )
            if state == "AWAITING_REVIEW" and not removed.rowcount:
                return
        migration.status = migration.phase
        migration.error_message = None
        migration.resume_at = None
        migration.rate_limit_retried = False

    def _can_run(self, migration_id: int, phase: str) -> bool:
        if self._stop.is_set():
            return False
        with Session(self.engine) as session:
            return (
                session.scalar(
                    select(Migration.status).where(Migration.id == migration_id)
                )
                == phase
            )

    def _verify_references(self, mid: int, reader: SearchReader) -> bool:
        while True:
            with Session(self.engine) as session:
                item = session.scalar(
                    select(Match)
                    .filter(
                        Match.migration_id == mid, Match.pending_spotify_id.is_not(None)
                    )
                    .order_by(Match.id)
                    .limit(1)
                )
                if item is None:
                    return True
                reference = item.pending_spotify_id
                version = item.decision_version
                source = source_track(session.get_one(Track, item.track_id))
            if not self._begin_track(mid, item.track_id):
                return False
            try:
                with meter_spotify(self.engine, mid, manual=True):
                    candidate = read_reference(
                        reader,
                        reference,
                        source,
                        self.settings.match_thresholds,
                        self.settings.match_max_search_attempts,
                    )
            except (ApiError, spotify.SpotifyError) as exc:
                if exc.code not in {
                    "spotify_not_found",
                    "spotify_track_unavailable",
                    "spotify_bad_request",
                }:
                    raise
                candidate = None
            with self.write() as session:
                match = session.get(Match, item.id)
                job = session.get_one(Migration, mid)
                if job.status == "CANCELLED":
                    return False
                if (
                    match is None
                    or match.decision_version != version
                    or match.pending_spotify_id != reference
                ):
                    continue
                if candidate is None:
                    update_decision(match, "reset")
                    match.reasons = ["reference_unavailable"]
                else:
                    match.candidates = with_selected(match.candidates, candidate)
                    update_decision(match, "select", candidate)
                    match_cache.remember(
                        session,
                        match,
                        session.get_one(Track, match.track_id),
                        self.settings.match_thresholds,
                    )
                job.rate_limit_retried = False

    def _begin_track(self, migration_id: int, track_id: int) -> bool:
        if self._stop.is_set():
            return False
        with self.write() as session:
            migration = session.get_one(Migration, migration_id)
            if migration.status != "MATCHING":
                return False
            migration.current_track_id = track_id
            return True

    def _next(self) -> tuple[Migration | None, float | None]:
        with self.write() as session:
            migration = session.scalar(
                select(Migration).where(Migration.status.in_(ACTIVE_MIGRATION_STATES))
            )
            if migration is None:
                return None, None
            if migration.auto_resume_pending:
                assert migration.resume_at is not None
                delay = migration.resume_at - time()
                if delay > 0:
                    # Re-evaluate the absolute deadline after a clock change or suspend.
                    return None, min(delay, 60.0)
                migration.rate_limit_retried = True
                migration.status = migration.phase
                migration.error_message = None
                migration.resume_at = None
                self._log_status(migration)
            if migration.status not in RUNNING:
                return None, None
            session.flush()
            self._executing_id = migration.id
            session.expunge(migration)
            return migration, None

    def _run(self) -> None:
        while True:
            self._wake.clear()
            if self._stop.is_set():
                return
            migration, delay = self._next()
            if migration is None:
                self._wake.wait(delay)
                continue
            try:
                self._execute(migration)
            finally:
                with self._idle:
                    self._executing_id = None
                    self._idle.notify_all()

    def _execute(self, migration: Migration) -> None:
        migration_id = migration.id

        def can_run() -> bool:
            return self._can_run(migration_id, migration.phase)

        if not can_run():
            return
        try:
            if migration.phase == "IMPORTING":
                with meter_spotify(self.engine, migration_id):
                    self._run_import(migration, can_run)
            elif migration.phase == "FETCHING":
                with Session(self.engine) as session:
                    source = active_connection(session, migration.source_connection_id)
                    token = read_credentials(source).decode()
                    user_id = source.external_user_id
                if run_source(
                    self.engine,
                    migration_id,
                    token,
                    user_id,
                    migration.options,
                    can_run=can_run,
                    write=self.write,
                ):
                    self._advance(migration_id, "FETCHING", "MATCHING")
            else:
                with self.open_reader(migration.target_connection_id) as reader:
                    guarded = InterruptibleReader(reader, can_run)
                    if not self._verify_references(migration_id, guarded):
                        return
                    finished = run_matching(
                        self.engine,
                        guarded,
                        migration_id,
                        max_attempts=self.settings.match_max_search_attempts,
                        thresholds=self.settings.match_thresholds,
                        begin_track=lambda track_id: self._begin_track(
                            migration_id, track_id
                        ),
                        write=self.write,
                        record_stop=lambda session, error: self._record_failure(
                            session, migration_id, error.code, error.retry_after
                        ),
                    )
                if finished and can_run():
                    self._advance(migration_id, "MATCHING", "AWAITING_REVIEW")
        except WorkInterrupted:
            return
        except spotify.SpotifyError as exc:
            self._fail(migration_id, exc.code, exc.retry_after)
        except yandex.IncompleteCollectionError:
            self._fail(migration_id, "yandex_incomplete_collection")
        except yandex.InvalidTokenError:
            self._fail(migration_id, "yandex_invalid_token")
        except yandex.ProviderTimeoutError:
            self._fail(migration_id, "yandex_timeout")
        except yandex.ProviderError:
            self._fail(migration_id, "yandex_unavailable")
        except CredentialError:
            self._fail(migration_id, "credentials_unavailable")
        except ApiError as exc:
            self._fail(migration_id, exc.code)
        except Exception:  # noqa: BLE001 - keep the worker alive without logging secrets
            self._fail(migration_id, "migration_internal_error")

    def _run_import(self, migration: Migration, can_run: Callable[[], bool]) -> None:
        with Session(self.engine) as session:
            confirmed = session.get_one(Migration, migration.id).confirmed_import
        if confirmed is None:
            raise ApiError(409, "import_not_confirmed")
        plan = ConfirmedImport.model_validate(confirmed).plan
        if (
            plan.migration_id != migration.id
            or plan.target_connection_id != migration.target_connection_id
        ):
            raise ApiError(409, "import_plan_invalid")
        if not run_liked_import(
            self.engine,
            plan,
            open_reader=self.open_reader,
            can_run=can_run,
            write=self.write,
        ):
            return
        if not run_playlist_creation(
            self.engine,
            plan,
            open_reader=self.open_reader,
            can_run=can_run,
            write=self.write,
        ):
            return
        if run_playlist_filling(
            self.engine,
            plan,
            open_reader=self.open_reader,
            can_run=can_run,
            write=self.write,
        ):
            self._advance(migration.id, "IMPORTING", "COMPLETED")

    def _advance(self, migration_id: int, old: str, new: str) -> None:
        with self.write() as session:
            migration = session.get_one(Migration, migration_id)
            if migration.status == old and not self._stop.is_set():
                if old == "FETCHING" and new == "MATCHING":
                    like_sync.compare(session, migration)
                if new == "AWAITING_REVIEW":
                    # A pause and immediate resume may have queued a link while a page was in flight.
                    if session.scalar(
                        select(Match.id).where(
                            Match.migration_id == migration_id,
                            Match.pending_spotify_id.is_not(None),
                        )
                    ):
                        return
                    session.execute(
                        delete(SearchQueue).where(
                            SearchQueue.migration_id == migration_id,
                            SearchQueue.track_id.in_(
                                select(Match.track_id).where(
                                    Match.migration_id == migration_id,
                                    Match.status != "ERROR",
                                )
                            ),
                        )
                    )
                migration.status = new
                if new in RUNNING:
                    migration.phase = new
                migration.current_track_id = None
                migration.error_message = None
                if new == "COMPLETED":
                    if migration.options.get("staged_revision"):
                        staged_import.finish(session, migration)
                    if migration.status == "COMPLETED":
                        migration.completed_at = datetime.now(UTC).replace(tzinfo=None)
                self._log_status(migration)

    def _fail(
        self, migration_id: int, code: str, retry_after: int | None = None
    ) -> None:
        with self.write() as session:
            if session.get_one(Migration, migration_id).phase == "IMPORTING":
                recover_playlist_creations(session, migration_id)
            self._record_failure(session, migration_id, code, retry_after)

    @staticmethod
    def _record_failure(
        session: Session, migration_id: int, code: str, retry_after: int | None
    ) -> None:
        wait_status = WAIT_STATES.get(code)
        migration = session.get_one(Migration, migration_id)
        if migration.status not in (*RUNNING, "PAUSED"):
            return
        migration.error_message = code
        if migration.status != "PAUSED":
            migration.status = wait_status or "FAILED"
        if wait_status is not None:
            if migration.phase == "IMPORTING" and migration.options.get(
                "staged_revision"
            ):
                migration.rate_limit_retried = True
            if retry_after is None and wait_status == "WAITING_RATE_LIMIT":
                retry_after = 1
            migration.resume_at = (
                time() + retry_after if retry_after is not None else None
            )
        logger.warning(
            "migration_interrupted",
            extra={
                "migration_id": migration_id,
                "phase": migration.phase,
                "status": migration.status,
                "reason": code,
                "retry_after": retry_after,
            },
        )
