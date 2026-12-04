import pytest
from pydantic import ValidationError

from app.config import Settings


def test_settings_read_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_PORT", "8081")
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")

    settings = Settings()

    assert settings.app_port == 8081
    assert settings.log_level == "DEBUG"


def test_log_level_defaults_to_info(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_PORT", "8080")
    monkeypatch.delenv("LOG_LEVEL", raising=False)

    assert Settings().log_level == "INFO"


def test_port_is_required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APP_PORT", raising=False)

    with pytest.raises(ValidationError, match="app_port"):
        Settings()


@pytest.mark.parametrize("port", ["0", "65536", "private-test-value"])
def test_invalid_port_is_rejected(monkeypatch: pytest.MonkeyPatch, port: str) -> None:
    monkeypatch.setenv("APP_PORT", port)

    with pytest.raises(ValidationError, match="app_port") as error:
        Settings()

    assert "private-test-value" not in str(error.value)


def test_invalid_log_level_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_PORT", "8080")
    monkeypatch.setenv("LOG_LEVEL", "VERBOSE")

    with pytest.raises(ValidationError, match="log_level"):
        Settings()
