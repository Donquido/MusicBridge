import os
from sqlite3 import Connection

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import make_url

DEFAULT_DATABASE_URL = "sqlite:///./musicbridge.db"


def create_database_engine(database_url: str | None = None) -> Engine:
    if database_url is None:
        database_url = os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL)
    url = make_url(database_url)
    if url.drivername not in {"sqlite", "sqlite+pysqlite"} or url.database in {
        None,
        "",
        ":memory:",
    }:
        raise ValueError("DATABASE_URL must point to a file-backed SQLite database")

    engine = create_engine(
        url, connect_args={"autocommit": False}, hide_parameters=True
    )

    @event.listens_for(engine, "connect")
    def configure_sqlite(connection: Connection, _record: object) -> None:
        connection.create_function(
            "casefold",
            1,
            lambda value: value.casefold() if isinstance(value, str) else None,
            deterministic=True,
        )
        # These PRAGMAs must run outside a transaction on each physical connection.
        connection.autocommit = True
        cursor = connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            if cursor.fetchone() != ("wal",):
                raise RuntimeError("SQLite could not enable WAL mode")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA secure_delete=ON")
        finally:
            cursor.close()
            connection.autocommit = False

    return engine
