from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.providers.spotify import CALLBACK_PATH


class Settings(BaseSettings):
    model_config = SettingsConfigDict(hide_input_in_errors=True)

    app_port: int = Field(ge=1, le=65535)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"

    http_timeout: float = Field(default=30, gt=0, allow_inf_nan=False)
    http_max_retries: int = Field(default=3, ge=0)

    spotify_client_id: str = ""
    spotify_redirect_uri: str = ""

    @field_validator("spotify_redirect_uri")
    @classmethod
    def validate_spotify_redirect_uri(cls, value: str) -> str:
        if not value:
            return value
        url = urlsplit(value)
        if (
            url.hostname in {None, "localhost"}
            or url.username is not None
            or url.query
            or url.fragment
            or url.path != CALLBACK_PATH
            or (
                url.scheme != "https"
                and not (url.scheme == "http" and url.hostname in {"127.0.0.1", "::1"})
            )
        ):
            raise ValueError("Invalid Spotify OAuth callback URL")
        return value

    @property
    def spotify_callback_url(self) -> str:
        return (
            self.spotify_redirect_uri
            or f"http://127.0.0.1:{self.app_port}{CALLBACK_PATH}"
        )
