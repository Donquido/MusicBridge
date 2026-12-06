from dataclasses import dataclass, field
from secrets import compare_digest, token_urlsafe
from threading import Lock
from time import monotonic, time

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse
from pydantic import ValidationError
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.connections import ConnectionInfo, active_connection
from app.api.errors import ApiError
from app.database.credentials import CredentialError, encrypt_credentials
from app.database.models import Connection
from app.database.queries import read_credentials, save_connection
from app.providers.spotify import (
    CALLBACK_PATH,
    PROVIDER,
    AccessTokenRejected,
    Account,
    ReauthorizationRequired,
    SpotifyClient,
    SpotifyError,
    Tokens,
)

router = APIRouter(tags=["connections"])
STATE_COOKIE = "musicbridge_spotify_state"
STATE_TTL = 600


@dataclass(frozen=True)
class PendingAuthorization:
    state: str = field(repr=False)
    verifier: str = field(repr=False)
    expires_at: float


class SpotifyAuthorization:
    def __init__(self) -> None:
        self._pending: PendingAuthorization | None = None
        self._state_lock = Lock()
        self.refresh_lock = Lock()

    def begin(self) -> PendingAuthorization:
        with self._state_lock:
            self._pending = PendingAuthorization(
                token_urlsafe(32), token_urlsafe(64), monotonic() + STATE_TTL
            )
            return self._pending

    def consume(self, state: str, cookie: str) -> str:
        with self._state_lock:
            pending = self._pending
            if (
                pending is None
                or pending.expires_at <= monotonic()
                or not compare_digest(state.encode(), pending.state.encode())
                or not compare_digest(cookie.encode(), pending.state.encode())
            ):
                raise ApiError(400, "spotify_invalid_state")
            self._pending = None
            return pending.verifier


def _spotify(request: Request) -> SpotifyClient:
    client = request.app.state.spotify_client
    if client is None:
        raise ApiError(503, "spotify_not_configured")
    return client


@router.get("/api/auth/spotify", status_code=302, response_class=RedirectResponse)
def start_spotify(request: Request) -> RedirectResponse:
    client = _spotify(request)
    pending = request.app.state.spotify_authorization.begin()
    response = RedirectResponse(
        client.authorization_url(pending.state, pending.verifier), 302
    )
    response.set_cookie(
        STATE_COOKIE,
        pending.state,
        max_age=STATE_TTL,
        path=CALLBACK_PATH,
        httponly=True,
        secure=client.redirect_uri.startswith("https:"),
        samesite="lax",
    )
    return response


@router.get(CALLBACK_PATH, status_code=303, response_class=RedirectResponse)
def spotify_callback(request: Request) -> RedirectResponse:
    client = _spotify(request)
    authorization = request.app.state.spotify_authorization
    states = request.query_params.getlist("state")
    if len(states) != 1:
        raise ApiError(400, "spotify_invalid_state")
    verifier = authorization.consume(states[0], request.cookies.get(STATE_COOKIE, ""))
    if "error" in request.query_params:
        raise ApiError(400, "spotify_authorization_denied")
    codes = request.query_params.getlist("code")
    if len(codes) != 1 or not codes[0]:
        raise ApiError(400, "spotify_missing_code")

    tokens = client.exchange_code(codes[0], verifier)
    account = client.profile(tokens.access_token)
    try:
        with Session(request.app.state.database_engine) as session, session.begin():
            save_connection(
                session,
                provider=PROVIDER,
                external_user_id=account.account_id,
                credentials=tokens.model_dump_json().encode(),
                display_name=account.display_name,
            )
    except IntegrityError:
        raise ApiError(409, "connection_conflict") from None

    response = RedirectResponse("/api/connections", 303)
    response.delete_cookie(
        STATE_COOKIE,
        path=CALLBACK_PATH,
        httponly=True,
        secure=client.redirect_uri.startswith("https:"),
        samesite="lax",
    )
    return response


def _load_tokens(connection: Connection) -> Tokens:
    try:
        return Tokens.model_validate_json(read_credentials(connection))
    except ValidationError:
        raise CredentialError("Invalid saved Spotify credentials") from None


def _store_refreshed_tokens(
    request: Request, connection_id: int, tokens: Tokens, ciphertext: bytes
) -> None:
    # A disconnect or a new login during the request takes precedence.
    with Session(request.app.state.database_engine) as session, session.begin():
        saved_id = session.scalar(
            update(Connection)
            .where(
                Connection.id == connection_id,
                Connection.encrypted_credentials == ciphertext,
            )
            .values(
                encrypted_credentials=encrypt_credentials(
                    tokens.model_dump_json().encode()
                )
            )
            .returning(Connection.id)
        )
        if saved_id is None:
            raise ApiError(409, "connection_changed")


def _refresh_profile(
    request: Request,
    client: SpotifyClient,
    connection_id: int,
    tokens: Tokens,
    ciphertext: bytes,
    account_id: str,
) -> Account:
    tokens = client.refresh(tokens)
    try:
        account = client.profile(tokens.access_token)
    except SpotifyError:
        # Keep a rotated refresh token even if Spotify's profile endpoint fails.
        _store_refreshed_tokens(request, connection_id, tokens, ciphertext)
        raise
    if account.account_id != account_id:
        raise ReauthorizationRequired
    _store_refreshed_tokens(request, connection_id, tokens, ciphertext)
    return account


@router.get("/api/connections/{connection_id}/profile")
def spotify_profile(connection_id: int, request: Request) -> ConnectionInfo:
    client = _spotify(request)
    with request.app.state.spotify_authorization.refresh_lock:
        with Session(request.app.state.database_engine) as session:
            connection = active_connection(session, connection_id)
            if connection.provider != PROVIDER:
                raise ApiError(404, "profile_not_available")
            tokens = _load_tokens(connection)
            ciphertext = connection.encrypted_credentials
            account_id = connection.external_user_id

        account = None
        if tokens.expires_at > time():
            try:
                account = client.profile(tokens.access_token)
            except AccessTokenRejected:
                pass
        if account is None:
            account = _refresh_profile(
                request, client, connection_id, tokens, ciphertext, account_id
            )
        if account.account_id != account_id:
            raise ReauthorizationRequired
        return ConnectionInfo(
            id=connection_id,
            provider=PROVIDER,
            external_user_id=account_id,
            display_name=account.display_name,
        )
