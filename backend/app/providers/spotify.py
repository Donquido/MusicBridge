from base64 import urlsafe_b64encode
from hashlib import sha256
from time import time
from urllib.parse import urlencode

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

PROVIDER = "spotify"
SCOPES = (
    "user-library-read",
    "user-library-modify",
    "playlist-read-private",
    "playlist-modify-private",
)
CALLBACK_PATH = "/api/auth/spotify/callback"
AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
PROFILE_URL = "https://api.spotify.com/v1/me"


class SpotifyError(Exception):
    def __init__(self, status_code: int, code: str) -> None:
        super().__init__(code)
        self.status_code = status_code
        self.code = code


class ReauthorizationRequired(SpotifyError):
    def __init__(self) -> None:
        super().__init__(401, "spotify_reauthorize")


class AccessTokenRejected(ReauthorizationRequired):
    pass


class Tokens(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    access_token: str = Field(min_length=1, repr=False)
    refresh_token: str = Field(min_length=1, repr=False)
    expires_at: float


class TokenResponse(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    access_token: str = Field(min_length=1, repr=False)
    refresh_token: str | None = Field(default=None, min_length=1, repr=False)
    token_type: str
    scope: str | None = None
    expires_in: int = Field(gt=0)


class Account(BaseModel):
    account_id: str = Field(min_length=1)
    display_name: str | None = None


class SpotifyClient:
    def __init__(self, client_id: str, redirect_uri: str, http: httpx.Client) -> None:
        self.client_id = client_id
        self.redirect_uri = redirect_uri
        self.http = http

    def authorization_url(self, state: str, verifier: str) -> str:
        challenge = (
            urlsafe_b64encode(sha256(verifier.encode()).digest()).decode().rstrip("=")
        )
        query = urlencode(
            {
                "client_id": self.client_id,
                "response_type": "code",
                "redirect_uri": self.redirect_uri,
                "scope": " ".join(SCOPES),
                "state": state,
                "code_challenge_method": "S256",
                "code_challenge": challenge,
            }
        )
        return f"{AUTHORIZE_URL}?{query}"

    def exchange_code(self, code: str, verifier: str) -> Tokens:
        return self._request_tokens(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self.redirect_uri,
                "code_verifier": verifier,
            }
        )

    def refresh(self, tokens: Tokens) -> Tokens:
        return self._request_tokens(
            {"grant_type": "refresh_token", "refresh_token": tokens.refresh_token},
            previous_refresh=tokens.refresh_token,
        )

    def profile(self, access_token: str) -> Account:
        response = self._send(
            "GET", PROFILE_URL, headers={"Authorization": f"Bearer {access_token}"}
        )
        if response.status_code == 401:
            raise AccessTokenRejected
        self._check_response(response)
        try:
            return Account.model_validate_json(response.content)
        except ValidationError:
            raise SpotifyError(502, "spotify_invalid_response") from None

    def _request_tokens(
        self, data: dict[str, str], previous_refresh: str | None = None
    ) -> Tokens:
        response = self._send(
            "POST", TOKEN_URL, data={**data, "client_id": self.client_id}
        )
        if response.status_code == 400:
            try:
                error = response.json()
            except ValueError:
                error = None
            if isinstance(error, dict) and error.get("error") == "invalid_grant":
                raise ReauthorizationRequired
        self._check_response(response)
        try:
            payload = TokenResponse.model_validate_json(response.content)
        except ValidationError:
            raise SpotifyError(502, "spotify_invalid_response") from None

        if (payload.scope is not None or previous_refresh is None) and not set(
            SCOPES
        ).issubset((payload.scope or "").split()):
            raise SpotifyError(403, "spotify_missing_scopes")
        refresh_token = payload.refresh_token or previous_refresh
        if payload.token_type.lower() != "bearer" or refresh_token is None:
            raise SpotifyError(502, "spotify_invalid_response")
        return Tokens(
            access_token=payload.access_token,
            refresh_token=refresh_token,
            expires_at=time() + payload.expires_in,
        )

    def _send(
        self,
        method: str,
        url: str,
        *,
        data: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        try:
            return self.http.request(method, url, data=data, headers=headers)
        except httpx.TimeoutException:
            raise SpotifyError(504, "spotify_timeout") from None
        except httpx.RequestError:
            raise SpotifyError(502, "spotify_unavailable") from None

    @staticmethod
    def _check_response(response: httpx.Response) -> None:
        if response.is_success:
            return
        if response.status_code == 403:
            raise SpotifyError(403, "spotify_access_denied")
        if response.status_code == 429:
            raise SpotifyError(429, "spotify_rate_limited")
        raise SpotifyError(502, "spotify_unavailable")
