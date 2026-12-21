import logging
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.util import CommandError
from cryptography.fernet import Fernet
from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database.credentials import CredentialError
from app.database.engine import create_database_engine
from app.database.queries import create_connection, get_connection, read_credentials
from quality.rehearse import rehearse

ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"
TOKEN = b"private-test-credential-musicbridge"


@pytest.fixture
def database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[Engine, Config]]:
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'test.db'}")
    monkeypatch.delenv("ENCRYPTION_KEY", raising=False)
    config = Config(str(ALEMBIC_INI))
    command.upgrade(config, "0001")
    engine = create_database_engine()
    try:
        yield engine, config
    finally:
        engine.dispose()


@pytest.fixture
def encryption_key(monkeypatch: pytest.MonkeyPatch) -> str:
    key = Fernet.generate_key().decode()
    monkeypatch.setenv("ENCRYPTION_KEY", key)
    return key


def test_new_database_contains_only_connections(
    database: tuple[Engine, Config],
) -> None:
    engine, config = database
    assert set(inspect(engine).get_table_names()) == {"alembic_version", "connections"}
    command.downgrade(config, "base")
    assert set(inspect(engine).get_table_names()) == {"alembic_version"}
    command.upgrade(config, "0001")
    assert set(inspect(engine).get_table_names()) == {"alembic_version", "connections"}


def test_previously_applied_0001_preserves_tables_and_rows(
    database: tuple[Engine, Config],
) -> None:
    engine, config = database
    # Reproduce the old version marker and a table with a connection reference.
    # The connections DDL is identical in both forms of 0001.
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE migrations (id INTEGER PRIMARY KEY, "
            "source_connection_id INTEGER NOT NULL REFERENCES connections (id))"
        )
        conn.execute(
            text(
                "INSERT INTO connections (id, provider, external_user_id, encrypted_credentials) "
                "VALUES (1, 'source', '1', :ciphertext)"
            ),
            {"ciphertext": b"legacy-ciphertext"},
        )
        conn.exec_driver_sql("INSERT INTO migrations VALUES (42, 1)")
        assert (
            conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
            == "0001"
        )

    command.upgrade(config, "0001")
    with pytest.raises(CommandError, match="Cannot downgrade 0001"):
        command.downgrade(config, "base")

    with engine.connect() as conn:
        assert (
            conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one()
            == "0001"
        )
        assert conn.exec_driver_sql("SELECT * FROM migrations").one() == (42, 1)
        assert (
            conn.exec_driver_sql(
                "SELECT encrypted_credentials FROM connections"
            ).scalar_one()
            == b"legacy-ciphertext"
        )


def test_each_connection_enforces_wal_and_foreign_keys(
    database: tuple[Engine, Config],
) -> None:
    engine, _ = database
    with engine.connect() as first, engine.connect() as second:
        for connection in (first, second):
            assert (
                connection.exec_driver_sql("PRAGMA journal_mode").scalar_one() == "wal"
            )
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1


def test_credentials_survive_reopening_database(
    database: tuple[Engine, Config],
    encryption_key: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    engine, _ = database
    with (
        caplog.at_level(logging.INFO, logger="sqlalchemy.engine"),
        Session(engine) as session,
        session.begin(),
    ):
        create_connection(
            session,
            provider="source",
            external_user_id="123",
            display_name="Test account",
            credentials=TOKEN,
        )

    with engine.connect() as conn:
        ciphertext = conn.exec_driver_sql(
            "SELECT encrypted_credentials FROM connections"
        ).scalar_one()
        assert ciphertext != TOKEN
        assert Fernet(encryption_key).decrypt(ciphertext) == TOKEN
    engine.dispose()

    reopened = create_database_engine()
    try:
        with Session(reopened) as session:
            account = get_connection(session, "source", "123")
            assert account is not None
            assert account.display_name == "Test account"
            assert read_credentials(account) == TOKEN
    finally:
        reopened.dispose()

    assert TOKEN.decode() not in caplog.text
    assert encryption_key not in caplog.text
    assert TOKEN not in Path(engine.url.database).read_bytes()


def test_wrong_key_leaves_credentials_untouched(
    database: tuple[Engine, Config],
    encryption_key: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    engine, _ = database
    with Session(engine) as session, session.begin():
        create_connection(
            session, provider="source", external_user_id="123", credentials=TOKEN
        )
    with Session(engine) as session:
        account = get_connection(session, "source", "123")
        assert account is not None
        original = account.encrypted_credentials
        wrong_key = Fernet.generate_key().decode()
        monkeypatch.setenv("ENCRYPTION_KEY", wrong_key)
        with pytest.raises(CredentialError, match="Cannot decrypt") as error:
            read_credentials(account)
        error_and_logs = str(error.value) + caplog.text
        assert all(
            secret not in error_and_logs
            for secret in (TOKEN.decode(), encryption_key, wrong_key, original.decode())
        )
        session.expire(account)
        assert account.encrypted_credentials == original
        monkeypatch.setenv("ENCRYPTION_KEY", encryption_key)
        assert read_credentials(account) == TOKEN


@pytest.mark.parametrize("key", [None, "", "invalid-secret-key"])
def test_missing_or_invalid_key_prevents_writes(
    database: tuple[Engine, Config], monkeypatch: pytest.MonkeyPatch, key: str | None
) -> None:
    engine, _ = database
    if key is not None:
        monkeypatch.setenv("ENCRYPTION_KEY", key)
    with Session(engine) as session:
        with (
            pytest.raises(CredentialError, match="ENCRYPTION_KEY") as error,
            session.begin(),
        ):
            create_connection(
                session, provider="source", external_user_id="123", credentials=TOKEN
            )
        assert "invalid-secret-key" not in str(error.value)
        assert get_connection(session, "source", "123") is None


def test_connection_identity_is_unique_per_provider(
    database: tuple[Engine, Config], encryption_key: str
) -> None:
    engine, _ = database
    with Session(engine) as session:
        with session.begin():
            for provider in ("first", "second"):
                create_connection(
                    session,
                    provider=provider,
                    external_user_id="123",
                    credentials=TOKEN,
                )
        with (
            pytest.raises(IntegrityError, match="UNIQUE constraint failed"),
            session.begin(),
        ):
            create_connection(
                session,
                provider="first",
                external_user_id="123",
                credentials=b"new-credential",
            )
        account = get_connection(session, "first", "123")
        assert account is not None
        assert read_credentials(account) == TOKEN


def test_rehearsal_refuses_database_with_wal(tmp_path: Path) -> None:
    snapshot = tmp_path / "live.db"
    snapshot.touch()
    (tmp_path / "live.db-wal").touch()
    with pytest.raises(ValueError, match="closed standalone"):
        rehearse(snapshot)
