import json
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.main import app, create_app


def test_health_and_public_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_PORT", "8081")
    monkeypatch.delenv("LOG_LEVEL", raising=False)
    monkeypatch.setenv("MUSICBRIDGE_TEST_SECRET", "private-test-value")

    with TestClient(app) as client:
        response = client.get("/health")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}
        settings_response = client.get("/api/settings")
        assert settings_response.status_code == 200
        assert settings_response.json() == {"app_port": 8081}


def test_missing_port_prevents_app_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APP_PORT", raising=False)

    with pytest.raises(ValidationError, match="app_port"), TestClient(app):
        pytest.fail("Application started without APP_PORT")


def test_errors_and_logs_exclude_request_and_exception_data(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("APP_PORT", "8080")
    monkeypatch.setenv("LOG_LEVEL", "INFO")
    secret = "private-test-value"
    test_app = create_app()

    @test_app.get("/denied")
    def denied() -> None:
        raise HTTPException(401, secret, headers={"WWW-Authenticate": "Bearer"})

    @test_app.get("/items/{item_id}")
    def item(item_id: int) -> int:
        return item_id

    @test_app.get("/broken")
    def broken() -> None:
        raise RuntimeError(secret)

    with TestClient(test_app) as client:
        for path, status, code in [
            ("/missing", 404, "http_error"),
            ("/denied", 401, "http_error"),
            (f"/items/{secret}", 422, "validation_error"),
            ("/broken", 500, "internal_error"),
        ]:
            response = client.get(
                path,
                params={"token": secret},
                headers={"Authorization": f"Bearer {secret}"},
            )
            assert response.status_code == status
            assert response.json() == {"error": {"code": code}}
            if status == 401:
                assert response.headers["WWW-Authenticate"] == "Bearer"

    logs = capsys.readouterr().err
    assert secret not in logs
    entries = [json.loads(line) for line in logs.splitlines()]
    assert [entry["event"] for entry in entries] == [
        "application_started",
        "http_error",
        "http_error",
        "validation_error",
        "internal_error",
        "application_stopped",
    ]
    assert [entry["status_code"] for entry in entries[1:-1]] == [404, 401, 422, 500]
    assert entries[-2]["level"] == "ERROR"


def test_packaged_frontend_shares_origin_with_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("APP_PORT", "8080")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'test.db'}")
    frontend = tmp_path / "static"
    monkeypatch.setattr("app.main.FRONTEND_DIR", frontend)
    with TestClient(create_app()) as backend_only:
        assert backend_only.get("/").status_code == 404

    assets = frontend / "assets"
    assets.mkdir(parents=True)
    (assets / "app-123.js").write_text("console.log('musicbridge')", encoding="utf-8")
    index = '<html><script src="/assets/app-123.js"></script></html>'
    (frontend / "index.html").write_text(index, encoding="utf-8")

    with TestClient(create_app()) as packaged:
        response = packaged.get("/")
        assert response.text == index
        assert response.headers["content-type"].startswith("text/html")
        assert response.headers["cache-control"] == "no-cache"
        head = packaged.head("/")
        assert head.status_code == 200 and not head.content
        assert packaged.get("/assets/app-123.js").text == "console.log('musicbridge')"
        assert packaged.get("/assets/missing.js").status_code == 404
        assert packaged.get("/health").json() == {"status": "ok"}
        missing = packaged.get("/api/missing")
        assert missing.status_code == 404 and missing.json() == {
            "error": {"code": "http_error"}
        }
