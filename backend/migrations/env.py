from collections.abc import Mapping

from alembic import context
from sqlalchemy import Connection

from app.database.engine import create_database_engine
from app.database.models import Base

# Earlier 0001 databases can retain these tables. Revisit a table when its
# model is introduced so Alembic can compare the existing schema.
LEGACY_TABLES = {
    "migrations",
    "tracks",
    "playlists",
    "playlist_items",
    "matches",
    "import_items",
}


def include_name(
    name: str | None, type_: str, _parent_names: Mapping[str, str | None]
) -> bool:
    return not (
        type_ == "table" and name in LEGACY_TABLES and name not in Base.metadata.tables
    )


def migrate(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=Base.metadata,
        include_name=include_name,
        transactional_ddl=True,
    )
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    context.configure(
        dialect_name="sqlite", target_metadata=Base.metadata, transactional_ddl=True
    )
    with context.begin_transaction():
        context.run_migrations()
else:
    connection = context.config.attributes.get("connection")
    if connection is not None:
        migrate(connection)
    else:
        engine = create_database_engine()
        try:
            with engine.connect() as connection:
                migrate(connection)
        finally:
            engine.dispose()
