from base64 import urlsafe_b64encode
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from time import sleep, time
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
API_URL = "https://api.spotify.com/v1"
PROFILE_URL = f"{API_URL}/me"
MAX_INLINE_RATE_LIMIT_WAIT = 5
# Leave room for local time zone conversion at the upper end of datetime.
MAX_RESUME_TIMESTAMP = datetime(9999, 12, 31, tzinfo=UTC).timestamp()
LIBRARY_BATCH_SIZE = 40
PLAYLIST_ADD_LIMIT = 100
PLAYLIST_PAGE_LIMIT = 50
TRANSIENT_ERRORS = (
    httpx.TimeoutException,
    httpx.NetworkError,
    httpx.RemoteProtocolError,
)
AMBIGUOUS_WRITE_ERRORS = (
    httpx.ReadTimeout,
    httpx.WriteTimeout,
    httpx.ReadError,
    httpx.WriteError,
    httpx.CloseError,
    httpx.DecodingError,
    httpx.RemoteProtocolError,
)


class SpotifyError(Exception):
    def __init__(
        self,
        status_code: int,
        code: str,
        *,
        upstream_status: int | None = None,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(code)
        self.status_code = status_code
        self.code = code
        self.upstream_status = upstream_status
        self.retry_after = retry_after


class ReauthorizationRequired(SpotifyError):
    def __init__(self, *, upstream_status: int | None = None) -> None:
        super().__init__(401, "spotify_reauthorize", upstream_status=upstream_status)


class AccessTokenRejected(ReauthorizationRequired):
    pass


class WriteOutcomeUnknown(SpotifyError):
    """The caller must reconcile the write with Spotify before repeating it."""

    def __init__(self, status_code: int, *, upstream_status: int | None = None) -> None:
        super().__init__(
            status_code,
            "spotify_write_outcome_unknown",
            upstream_status=upstream_status,
        )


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


PLAYLIST_ID_PATTERN = r"^[A-Za-z0-9]{22}$"


class Account(BaseModel):
    account_id: str = Field(min_length=1)
    id: str | None = None
    display_name: str | None = None


@dataclass
class RequestBudget:
    remaining: int
    before_attempt: Callable[[], None] | None = None


attempt_observer: ContextVar[Callable[[str, bool, bool, str | None], None] | None] = (
    ContextVar("spotify_attempt", default=None)
)


def _operation(method: str, url: str) -> str:
    if url in {TOKEN_URL, PROFILE_URL}:
        return "oauth"
    if method.upper() not in {"GET", "HEAD"}:
        return "write"
    if url == API_URL + "/me/library/contains":
        return "library"
    if url == API_URL + "/search" or url.startswith(API_URL + "/tracks/"):
        return "search"
    return "verify"


class SpotifyClient:
    def __init__(
        self,
        client_id: str,
        redirect_uri: str,
        http: httpx.Client,
        *,
        max_retries: int = 3,
    ) -> None:
        self.client_id = client_id
        self.redirect_uri = redirect_uri
        self.http = http
        self.max_retries = max_retries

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

    def api_request(
        self,
        method: str,
        path: str,
        access_token: str,
        *,
        params: httpx.QueryParams | dict[str, str] | None = None,
        json: dict[str, object] | None = None,
        budget: RequestBudget | None = None,
        after_refresh: bool = False,
    ) -> httpx.Response:
        if not path.startswith("/"):
            raise ValueError("Spotify API path must start with a slash")
        return self._send(
            method,
            f"{API_URL}{path}",
            headers={"Authorization": f"Bearer {access_token}"},
            params=params,
            json=json,
            budget=budget,
            after_refresh=after_refresh,
        )

    def profile(self, access_token: str) -> Account:
        response = self.api_request("GET", "/me", access_token)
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
        params: httpx.QueryParams | dict[str, str] | None = None,
        json: dict[str, object] | None = None,
        budget: RequestBudget | None = None,
        after_refresh: bool = False,
    ) -> httpx.Response:
        safe_read = method.upper() in {"GET", "HEAD"}
        oauth = url == TOKEN_URL
        observer = attempt_observer.get()

        def record(error: str | None = None) -> None:
            if observer is not None:
                observer(
                    _operation(method, url),
                    attempt > 0,
                    after_refresh and attempt == 0,
                    error,
                )

        attempt = 0
        while True:
            if budget is not None:
                if budget.remaining <= 0:
                    raise SpotifyError(429, "spotify_search_budget_exhausted")
                if budget.before_attempt is not None:
                    budget.before_attempt()
                budget.remaining -= 1
            delay = 2 ** min(attempt, 2)
            try:
                response = self.http.request(
                    method, url, data=data, headers=headers, params=params, json=json
                )
            except httpx.RequestError as exc:
                record()
                status = 504 if isinstance(exc, httpx.TimeoutException) else 502
                if (
                    not safe_read
                    and not oauth
                    and isinstance(exc, AMBIGUOUS_WRITE_ERRORS)
                ):
                    raise WriteOutcomeUnknown(status) from None
                code = "spotify_timeout" if status == 504 else "spotify_unavailable"
                error = SpotifyError(status, code)
                transient = isinstance(exc, TRANSIENT_ERRORS)
            else:
                if response.is_success:
                    record()
                    return response
                error = self._response_error(
                    response, oauth=oauth, write=not safe_read and not oauth
                )
                record(error.code)
                transient = 500 <= response.status_code <= 599
                if error.code == "spotify_rate_limited":
                    delay = (
                        error.retry_after if error.retry_after is not None else delay
                    )
                    error.retry_after = delay
                    transient = delay <= MAX_INLINE_RATE_LIMIT_WAIT

            if not (
                safe_read
                and transient
                and attempt < self.max_retries
                and (budget is None or budget.remaining > 0)
            ):
                raise error from None
            sleep(delay)
            attempt += 1

    @staticmethod
    def _response_error(
        response: httpx.Response, *, oauth: bool, write: bool
    ) -> SpotifyError:
        status = response.status_code
        if oauth and status == 400 and _error_body(response) == "invalid_grant":
            return ReauthorizationRequired(upstream_status=status)
        if not oauth and status == 401:
            return AccessTokenRejected(upstream_status=status)
        if status == 429:
            error = _error_body(response)
            quota_exceeded = (
                isinstance(error, dict) and error.get("reason") == "QUOTA_EXCEEDED"
            )
            return SpotifyError(
                429,
                "spotify_quota_exceeded" if quota_exceeded else "spotify_rate_limited",
                upstream_status=status,
                retry_after=_retry_after(response),
            )
        if write and 500 <= status <= 599:
            return WriteOutcomeUnknown(502, upstream_status=status)
        client_errors = {
            400: "spotify_bad_request",
            403: "spotify_access_denied",
            404: "spotify_not_found",
        }
        code = client_errors.get(status)
        if code is not None:
            return SpotifyError(status, code, upstream_status=status)
        return SpotifyError(502, "spotify_unavailable", upstream_status=status)


def _error_body(response: httpx.Response) -> object:
    try:
        body = response.json()
    except ValueError:
        return None
    return body.get("error") if isinstance(body, dict) else None


def _retry_after(response: httpx.Response) -> int | None:
    value = response.headers.get("Retry-After", "").strip()
    # Only decimal delay-seconds. Reject malformed or unrepresentable deadlines.
    if not value.isascii() or not value.isdecimal():
        return None
    digits = value.lstrip("0") or "0"
    if len(digits) > 12:
        return None
    seconds = int(digits)
    return seconds if seconds + time() < MAX_RESUME_TIMESTAMP else None
