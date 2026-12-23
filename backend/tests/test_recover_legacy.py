import sqlite3

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.api.errors import ApiError
from app.database.models import Base, Match, Migration, Track
from quality.recover_legacy import run


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "legacy.db"
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    with Session(engine) as session, session.begin():
        flags = {str(i): {"flag": True, "duration": 185000} for i in range(1, 6)}
        session.add(
            Migration(
                id=1,
                status="PAUSED",
                source_connection_id=1,
                target_connection_id=2,
                explicit_review={"flags": flags, "undo": [{"id": 99}]},
            )
        )
        for i in range(1, 6):
            session.add(
                Track(
                    id=i,
                    source_id=str(i),
                    provider="yandex",
                    title="Song",
                    artists=["Band"],
                    album="Album",
                    duration_ms=185000,
                )
            )
            c = {
                "id": str(i) * 22,
                "name": "Song",
                "artists": ["Band"],
                "album": "Album",
                "duration_ms": 185000,
                "versions": ["explicit"],
                "auto_blockers": ["explicit_unknown"],
                "score": 100,
                "external_ids_isrc": "USAAA0600001",
                "is_playable": True,
                "criteria": [
                    {"name": k, "score": 100} for k in ("title", "artists", "album")
                ],
                "reasons": ["explicit_unknown", "version_missing"],
            }
            if i == 4:
                c["explicit"] = True
                c["candidate_count"] = 1
            rows = [c, dict(c, id="Z" * 22, score=90)] if i == 3 else [c]
            session.add(
                Match(
                    id=i,
                    migration_id=1,
                    track_id=i,
                    status="REVIEW_REQUIRED",
                    manually_selected=i == 5,
                    confidence=98,
                    reasons=["explicit_unknown"],
                    candidates=rows,
                )
            )
    engine.dispose()
    with sqlite3.connect(path) as con:
        con.execute("create table alembic_version as select '0018' as version_num")
    con.close()
    return path


def test_preview_exclusions_and_undo(db):
    original = db.read_bytes()
    view = run(db, 1)
    assert db.read_bytes() == original
    assert (view["eligible"], view["individual"]) == (2, 1)
    assert view["rows"][2]["blockers"] == ["close_alternative"]
    with pytest.raises(ValueError):
        run(db, 1, apply=view["token"], exclude=[2])
    filtered = run(db, 1, exclude=[2])
    applied = run(db, 1, exclude=[2], apply=filtered["token"])
    assert applied == run(db, 1)
    assert applied["applied"] == 1
    with pytest.raises(ValueError):
        run(db, 1, apply=view["token"])
    assert run(db, 1, undo=applied["undo_token"]) == {"restored": 1}
    with pytest.raises(ValueError):
        run(db, 1, apply=view["token"])
    with sqlite3.connect(db) as con:
        assert con.execute(
            "select confidence,decision_version,status from matches where id=1"
        ).fetchone() == (98, 2, "REVIEW_REQUIRED")
        assert con.execute(
            "select json_extract(explicit_review,'$.undo[0].id') from migrations"
        ).fetchone() == (99,)


def test_atomic_conflict_and_import_guard(db):
    token = run(db, 1, apply=run(db, 1)["token"])["undo_token"]
    with sqlite3.connect(db) as con:
        con.execute("update matches set decision_version=3 where id=2")
    with pytest.raises(ValueError):
        run(db, 1, undo=token)
    with sqlite3.connect(db) as con:
        assert con.execute(
            "select count(*) from matches where status='MATCHED'"
        ).fetchone() == (2,)
        con.execute("update migrations set confirmed_import='{}'")
    with pytest.raises(ApiError):
        run(db, 1, undo=token)
