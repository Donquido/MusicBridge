"""Rehearse Alembic and snapshot recovery without starting the application."""

import argparse
import hashlib
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from alembic import command
from alembic.config import Config

from app.database.engine import create_database_engine


def inspect_copy(path: Path, columns: dict[str, list[str]]) -> tuple[str, str]:
    digest = hashlib.sha256()
    with closing(sqlite3.connect(path)) as db:
        if (
            db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
            or db.execute("PRAGMA foreign_key_check").fetchone()
        ):
            raise ValueError("Database integrity check failed")
        (version,) = db.execute("SELECT version_num FROM alembic_version").fetchall()
        if not columns:
            for (name,) in db.execute(
                "SELECT name FROM sqlite_schema WHERE type='table' AND name != 'alembic_version'"
            ):
                columns[name] = [
                    row[0]
                    for row in db.execute(
                        "SELECT name FROM pragma_table_info(?)", (name,)
                    )
                ]
        for name, fields in columns.items():
            if not all(s.isidentifier() for s in [name, *fields]):
                raise ValueError("Unexpected schema identifier")
            projection = ",".join(f't."{field}"' for field in fields)
            for row in db.execute(
                f'SELECT {projection} FROM "{name}" AS t ORDER BY t.rowid'
            ):
                digest.update(repr((name, row)).encode())
    return version[0], digest.hexdigest()


def rehearse(snapshot: Path) -> tuple[str, str]:
    source = snapshot.resolve(strict=True)
    if any(
        Path(str(source) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")
    ):
        raise ValueError("Use a closed standalone SQLite backup")
    with TemporaryDirectory() as work:
        candidate = Path(work) / "candidate.db"
        restored = Path(work) / "restored.db"
        with closing(sqlite3.connect(source.as_uri() + "?immutable=1", uri=True)) as db:
            for path in (candidate, restored):
                with closing(sqlite3.connect(path)) as copy:
                    db.backup(copy)
        columns: dict[str, list[str]] = {}
        before = inspect_copy(candidate, columns)
        engine = create_database_engine(f"sqlite:///{candidate}")
        try:
            config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
            with engine.connect() as connection:
                config.attributes["connection"] = connection
                command.upgrade(config, "head")
                connection.commit()
                command.check(config)
        finally:
            engine.dispose()
        after = inspect_copy(candidate, columns)
        if after[1] != before[1] or inspect_copy(restored, columns) != before:
            raise ValueError("Original data changed during upgrade or recovery")
        return before[0], after[0]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    old, new = rehearse(parser.parse_args().snapshot)
    print(f"{old} -> {new}, restored {old}. Original rows and integrity checks OK.")
