from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.errors import ApiError
from app.database.models import ACTIVE_MIGRATION_STATES, Migration
from app.services.import_report import ImportReport, Outcome, build_report, iso_utc
from app.services.local_data import (
    connection_data_scope,
    delete_migration_history,
    erase_connection_data,
)

router = APIRouter(prefix="/api", tags=["reports"])
NO_STORE = {"Cache-Control": "no-store"}


def _history_entry(
    migration_id: int, status: str, created: datetime, completed: datetime | None
) -> dict[str, object]:
    return {
        "id": migration_id,
        "status": status,
        "created_at": iso_utc(created),
        "completed_at": iso_utc(completed),
    }


@router.get("/migrations")
def migration_history(
    request: Request,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> JSONResponse:
    with Session(request.app.state.database_engine) as session:
        total = session.scalar(select(func.count()).select_from(Migration))
        entries = select(
            Migration.id, Migration.status, Migration.created_at, Migration.completed_at
        )
        items = session.execute(
            entries.order_by(Migration.id.desc()).offset(offset).limit(limit)
        )
        active = session.execute(
            entries.where(Migration.status.in_(ACTIVE_MIGRATION_STATES))
        ).one_or_none()
        return JSONResponse(
            {
                "total": total,
                "offset": offset,
                "limit": limit,
                "active": _history_entry(*active) if active else None,
                "items": [_history_entry(*entry) for entry in items],
            },
            headers=NO_STORE,
        )


def _report(request: Request, migration_id: int) -> ImportReport:
    with Session(request.app.state.database_engine) as session:
        migration = session.get(Migration, migration_id)
        if migration is None:
            raise ApiError(404, "migration_not_found")
        return build_report(session, migration)


@router.get("/migrations/{migration_id}/report")
def migration_report(
    migration_id: int,
    request: Request,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    outcome: Outcome | None = None,
    q: Annotated[str | None, Query(max_length=250)] = None,
) -> JSONResponse:
    report = _report(request, migration_id)
    rows = report.positions
    if outcome is not None:
        rows = [row for row in rows if row["outcome"] == outcome]
    needle = q.strip().casefold() if q else ""
    if needle:
        rows = [row for row in rows if needle in (row["source_title"] or "").casefold()]
    return JSONResponse(
        {
            **report.summary,
            "destinations": report.destinations,
            "positions": {
                "total": len(rows),
                "offset": offset,
                "limit": limit,
                "items": rows[offset : offset + limit],
            },
        },
        headers=NO_STORE,
    )


@router.get("/migrations/{migration_id}/report/export")
def export_report(
    migration_id: int,
    request: Request,
    output: Annotated[Literal["csv", "json"], Query(alias="format")] = "json",
) -> Response:
    report = _report(request, migration_id)
    headers = {
        **NO_STORE,
        "Content-Disposition": f'attachment; filename="migration-{migration_id}.{output}"',
    }
    if output == "csv":
        return Response(report.csv(), media_type="text/csv", headers=headers)
    return JSONResponse(report.export(), headers=headers)


@router.delete("/migrations/{migration_id}", status_code=204)
def remove_history(migration_id: int, request: Request) -> Response:
    delete_migration_history(request, migration_id)
    return Response(status_code=204)


@router.get("/data")
def local_data_scope(
    request: Request,
    connection_id: Annotated[int | None, Query(gt=0)] = None,
) -> JSONResponse:
    if not request.app.state.migration_worker.available:
        raise ApiError(503, "migration_schema_unavailable")
    with Session(request.app.state.database_engine) as session:
        return JSONResponse(
            connection_data_scope(session, connection_id), headers=NO_STORE
        )


@router.delete("/data", status_code=204)
def clear_local_data(request: Request) -> Response:
    erase_connection_data(request)
    return Response(status_code=204)
