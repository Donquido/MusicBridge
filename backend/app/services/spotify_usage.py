"""Task-scoped Spotify telemetry. Never persist URLs, parameters or tokens."""

import logging
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Engine, func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database.models import SpotifyUsage
from app.providers.spotify import attempt_observer

logger = logging.getLogger(__name__)


@contextmanager
def meter_spotify(
    engine: Engine,
    migration_id: int,
    *,
    track_key: int = 0,
    manual: bool = False,
    pass_number: int = 1,
) -> Iterator[None]:
    def record(operation: str, retry: bool, refreshed: bool, error: str | None) -> None:
        if manual and operation == "search":
            operation = "manual"
        increments = {
            "attempts": 1,
            "retries": int(retry),
            "after_refresh": int(refreshed),
            "rate_limited": int(error == "spotify_rate_limited"),
            "quota_exceeded": int(error == "spotify_quota_exceeded"),
        }
        stmt = insert(SpotifyUsage).values(
            migration_id=migration_id,
            pass_number=pass_number,
            operation=operation,
            track_key=track_key if operation == "search" else 0,
            **increments,
        )
        try:
            with engine.begin() as conn:
                conn.execute(
                    stmt.on_conflict_do_update(
                        index_elements=list(SpotifyUsage.__table__.primary_key),
                        set_={
                            name: getattr(SpotifyUsage, name) + value
                            for name, value in increments.items()
                        },
                    )
                )
        except SQLAlchemyError:
            # A metrics failure must never turn an acknowledged POST into a retry.
            logger.warning(
                "spotify_usage_not_saved", extra={"migration_id": migration_id}
            )

    token = attempt_observer.set(record)
    try:
        yield
    finally:
        attempt_observer.reset(token)


def record_candidate_hit(session: Session, migration_id: int) -> None:
    """A successful manual choice from candidates already stored in SQLite."""
    _record_hit(session, migration_id, "manual")


def record_mapping_hit(session: Session, migration_id: int) -> None:
    _record_hit(session, migration_id, "mapping")


def _record_hit(session: Session, migration_id: int, operation: str) -> None:
    stmt = insert(SpotifyUsage).values(
        migration_id=migration_id,
        pass_number=1,
        operation=operation,
        track_key=0,
        cache_hits=1,
    )
    session.execute(
        stmt.on_conflict_do_update(
            index_elements=list(SpotifyUsage.__table__.primary_key),
            set_={"cache_hits": SpotifyUsage.cache_hits + 1},
        )
    )


def usage_summary(session: Session, migration_id: int) -> dict[str, object]:
    u = SpotifyUsage
    operations = {
        "search": 0,
        "manual": 0,
        "library": 0,
        "write": 0,
        "verify": 0,
        "oauth": 0,
    }
    counters = {
        "retries": 0,
        "after_refresh": 0,
        "rate_limited": 0,
        "quota_exceeded": 0,
        "cache_hits": 0,
    }
    search_passes = dict(
        session.execute(
            select(u.pass_number, func.sum(u.attempts))
            .where(u.migration_id == migration_id, u.operation == "search")
            .group_by(u.pass_number)
        ).all()
    )
    legacy = None
    mapping_hits = 0
    for operation, attempts, *values in session.execute(
        select(
            u.operation,
            func.sum(u.attempts),
            *(func.sum(getattr(u, key)) for key in counters),
        )
        .where(u.migration_id == migration_id)
        .group_by(u.operation)
    ):
        totals = dict(zip(counters, values, strict=True))
        if operation == "mapping":
            mapping_hits = totals["cache_hits"]
            continue
        if operation == "legacy":
            legacy = attempts
            continue
        operations[operation] = attempts
        for key, value in totals.items():
            counters[key] += value
    per_track = (
        select(func.sum(u.attempts).label("n"))
        .where(u.migration_id == migration_id, u.operation == "search")
        .group_by(u.track_key)
        .subquery()
    )
    histogram = dict(
        session.execute(
            select(per_track.c.n, func.count())
            .group_by(per_track.c.n)
            .order_by(per_track.c.n)
        ).all()
    )
    searched = sum(histogram.values())
    return dict(
        total=sum(operations.values()),
        mapping_hits=mapping_hits,
        search_passes=search_passes,
        operations=operations,
        **counters,
        historical_estimate=legacy,
        distribution=histogram,
        searched_tracks=searched,
        searches_per_track=round(operations["search"] / searched, 2)
        if searched
        else None,
    )
