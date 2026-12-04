import json
import logging
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock

import pytest
from alembic import command
from alembic.config import Config
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from requests.exceptions import Timeout
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.engine import create_database_engine
from app.database.models import Connection
from app.database.queries import read_credentials
from app.main import create_app

TOKEN = "mock-oauth-token"
ACCOUNT_URL = "https://api.music.yandex.net/account/status"
PLAYLISTS_URL = "https://api.music.yandex.net/users/123/playlists/list"
ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"


def upstream(status: int, data: object) -> Mock:
    return Mock(status_code=status, content=json.dumps(data).encode())


def account(display_name: str | None = "Тестовый аккаунт") -> Mock:
    return upstream(
        200,
        {
            "result": {
                "account": {
                    "uid": 123,
                    "displayName": display_name,
                    "login": "test-account",
                    "now": "2026-12-05T00:00:00Z",
                    "serviceAvailable": True,
                }
            }
        },
    )


@pytest.fixture
def external_http(monkeypatch: pytest.MonkeyPatch) -> Mock:
    request = Mock(side_effect=AssertionError("Unexpected external HTTP request"))
    monkeypatch.setattr("requests.request", request)
    return request


@pytest.fixture
def api(
    external_http: Mock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[TestClient]:
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'test.db'}")
    monkeypatch.setenv("APP_PORT", "8080")
    monkeypatch.setenv("LOG_LEVEL", "INFO")
    monkeypatch.setenv("ENCRYPTION_KEY", Fernet.generate_key().decode())
    command.upgrade(Config(str(ALEMBIC_INI)), "head")
    with TestClient(create_app()) as client:
        yield client


def test_connect_list_collections_and_disconnect(
    api: TestClient, external_http: Mock
) -> None:
    external_http.side_effect = [
        account(),
        upstream(
            200,
            {
                "result": [
                    {
                        "kind": 7,
                        "title": "Плейлист",
                        "description": "Описание",
                        "trackCount": 13,
                        "cover": None,
                    },
                    {"kind": 8, "title": "Пустой", "trackCount": 0, "cover": None},
                ]
            },
        ),
    ]
    engine = api.app.state.database_engine
    response = api.post("/api/connections/yandex", json={"token": TOKEN})
    assert response.status_code == 200
    connection = {
        "id": 1,
        "provider": "yandex",
        "external_user_id": "123",
        "display_name": "Тестовый аккаунт",
    }
    assert response.json() == connection
    assert api.get("/api/connections").json() == [connection]
    with Session(engine) as session:
        record = session.get(Connection, 1)
        assert record is not None
        assert record.encrypted_credentials != TOKEN.encode()
        assert read_credentials(record) == TOKEN.encode()

    response = api.get("/api/connections/1/collections")
    assert response.status_code == 200
    assert response.json() == [
        {
            "id": "liked_tracks",
            "kind": "liked_tracks",
            "title": "Мне нравится",
            "description": None,
            "track_count": None,
        },
        {
            "id": "7",
            "kind": "playlist",
            "title": "Плейлист",
            "description": "Описание",
            "track_count": 13,
        },
        {
            "id": "8",
            "kind": "playlist",
            "title": "Пустой",
            "description": None,
            "track_count": 0,
        },
    ]

    response = api.delete("/api/connections/1")
    assert response.status_code == 204
    assert response.content == b""
    assert api.get("/api/connections").json() == []
    assert api.get("/api/connections/1/collections").status_code == 404
    assert api.delete("/api/connections/1").status_code == 404
    with Session(engine) as session:
        assert session.scalar(select(Connection.encrypted_credentials)) == b""

    assert [entry.args for entry in external_http.call_args_list] == [
        ("GET", ACCOUNT_URL),
        ("GET", PLAYLISTS_URL),
    ]
    for entry in external_http.call_args_list:
        assert entry.kwargs["headers"]["Authorization"] == f"OAuth {TOKEN}"
        assert entry.kwargs["timeout"] == 10


@pytest.mark.parametrize(
    ("upstream_error", "status", "code"),
    [
        (upstream(401, {"error": {"message": TOKEN}}), 401, "yandex_invalid_token"),
        (upstream(200, {"result": {"account": None}}), 401, "yandex_invalid_token"),
        (Timeout(TOKEN), 504, "yandex_timeout"),
        (upstream(502, {"error": {"message": TOKEN}}), 502, "yandex_unavailable"),
    ],
)
def test_failed_account_check_does_not_store_token(
    api: TestClient,
    external_http: Mock,
    capsys: pytest.CaptureFixture[str],
    upstream_error: Mock | Exception,
    status: int,
    code: str,
) -> None:
    external_http.side_effect = [upstream_error]
    response = api.post("/api/connections/yandex", json={"token": TOKEN})
    assert response.status_code == status
    assert response.json() == {"error": {"code": code}}
    assert TOKEN not in response.text
    assert TOKEN not in capsys.readouterr().err
    assert api.get("/api/connections").json() == []
    with Session(api.app.state.database_engine) as session:
        assert session.scalar(select(Connection.id)) is None


def test_empty_token_is_rejected_before_upstream_call(
    api: TestClient, external_http: Mock
) -> None:
    assert api.post("/api/connections/yandex", json={"token": "   "}).status_code == 422
    external_http.assert_not_called()


def test_expired_saved_token_is_reported_and_can_be_replaced(
    api: TestClient, external_http: Mock
) -> None:
    external_http.side_effect = [
        account(),
        upstream(403, {"error": {"message": TOKEN}}),
        account(None),
        upstream(200, {"result": []}),
    ]
    connection_id = api.post("/api/connections/yandex", json={"token": TOKEN}).json()[
        "id"
    ]
    url = f"/api/connections/{connection_id}/collections"
    response = api.get(url)
    assert response.status_code == 401
    assert response.json() == {"error": {"code": "yandex_invalid_token"}}
    assert len(api.get("/api/connections").json()) == 1

    response = api.post(
        "/api/connections/yandex", json={"token": "replacement-test-token"}
    )
    assert response.status_code == 200
    assert response.json()["id"] == connection_id
    assert response.json()["display_name"] == "test-account"
    assert [item["kind"] for item in api.get(url).json()] == ["liked_tracks"]
    assert (
        external_http.call_args.kwargs["headers"]["Authorization"]
        == "OAuth replacement-test-token"
    )


def test_wrong_key_does_not_overwrite_existing_credentials(
    api: TestClient, external_http: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    external_http.side_effect = [account(), account()]
    assert api.post("/api/connections/yandex", json={"token": TOKEN}).status_code == 200
    engine = api.app.state.database_engine
    with Session(engine) as session:
        original = session.scalar(select(Connection.encrypted_credentials))
    monkeypatch.setenv("ENCRYPTION_KEY", Fernet.generate_key().decode())

    response = api.post(
        "/api/connections/yandex", json={"token": "replacement-test-token"}
    )
    assert response.status_code == 503
    assert response.json() == {"error": {"code": "credentials_unavailable"}}
    assert api.get("/api/connections/1/collections").status_code == 503
    assert external_http.call_count == 2
    with Session(engine) as session:
        assert session.scalar(select(Connection.encrypted_credentials)) == original


def test_disconnect_keeps_referenced_account_and_requires_no_key(
    api: TestClient,
    external_http: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    external_http.side_effect = [account()]
    assert api.post("/api/connections/yandex", json={"token": TOKEN}).status_code == 200
    engine = create_database_engine()
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql(
                "CREATE TABLE migrations (connection_id INTEGER REFERENCES connections(id))"
            )
            conn.exec_driver_sql("INSERT INTO migrations VALUES (1)")
        monkeypatch.delenv("ENCRYPTION_KEY")
        assert api.delete("/api/connections/1").status_code == 204
        assert api.get("/api/connections").json() == []
        with engine.connect() as conn:
            assert (
                conn.exec_driver_sql(
                    "SELECT connection_id FROM migrations"
                ).scalar_one()
                == 1
            )
            assert (
                conn.exec_driver_sql(
                    "SELECT encrypted_credentials FROM connections"
                ).scalar_one()
                == b""
            )
    finally:
        engine.dispose()
    external_http.assert_called_once()


def test_sdk_debug_does_not_log_unparseable_response(
    api: TestClient, external_http: Mock, caplog: pytest.LogCaptureFixture
) -> None:
    external_http.side_effect = [
        Mock(status_code=200, content=b"\xff" + TOKEN.encode())
    ]
    with caplog.at_level(logging.DEBUG):
        response = api.post("/api/connections/yandex", json={"token": TOKEN})
    assert response.status_code == 502
    assert response.json() == {"error": {"code": "yandex_unavailable"}}
    assert TOKEN not in caplog.text
