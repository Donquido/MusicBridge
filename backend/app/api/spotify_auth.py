from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from secrets import compare_digest, token_urlsafe
from threading import Lock
from time import monotonic, time
from typing import Literal
from urllib.parse import urlencode
from weakref import WeakValueDictionary

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field, StrictBool, TypeAdapter, ValidationError
from sqlalchemy import Engine, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.connections import ConnectionInfo, active_connection
from app.api.errors import ApiError
from app.database.credentials import CredentialError, encrypt_credentials
from app.database.models import Connection
from app.database.queries import read_credentials, save_connection
from app.providers.spotify import (
    CALLBACK_PATH,
    LIBRARY_BATCH_SIZE,
    PLAYLIST_ADD_LIMIT,
    PLAYLIST_ID_PATTERN,
    PLAYLIST_PAGE_LIMIT,
    PROVIDER,
    AccessTokenRejected,
    Account,
    ReauthorizationRequired,
    RequestBudget,
    SpotifyClient,
    SpotifyError,
    Tokens,
    WriteOutcomeUnknown,
)

router = APIRouter(tags=["connections"])
STATE_COOKIE = "musicbridge_spotify_state"
STATE_TTL = 600
DashboardReturn = Literal["dashboard", "preview", "app"]
DASHBOARD_URLS = {
    "dashboard": "http://127.0.0.1:5173/",
    "preview": "http://127.0.0.1:4173/",
    "app": "/",
}


@dataclass(frozen=True)
class PendingAuthorization:
    state: str = field(repr=False)
    verifier: str = field(repr=False)
    expires_at: float
    return_to: DashboardReturn | None = None


class SpotifyAuthorization:
    def __init__(self) -> None:
        self._pending: PendingAuthorization | None = None
        self._state_lock = Lock()
        self._connection_locks: WeakValueDictionary[int, Lock] = WeakValueDictionary()

    def connection_lock(self, connection_id: int) -> Lock:
        with self._state_lock:
            lock = self._connection_locks.get(connection_id)
            if lock is None:
                lock = Lock()
                self._connection_locks[connection_id] = lock
            return lock

    def clear(self) -> None:
        with self._state_lock:
            self._pending = None

    def begin(self, return_to: DashboardReturn | None = None) -> PendingAuthorization:
        with self._state_lock:
            self._pending = PendingAuthorization(
                token_urlsafe(32), token_urlsafe(64), monotonic() + STATE_TTL, return_to
            )
            return self._pending

    def consume(self, state: str, cookie: str) -> PendingAuthorization:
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
            return pending


def _spotify(request: Request) -> SpotifyClient:
    client = request.app.state.spotify_client
    if client is None:
        raise ApiError(503, "spotify_not_configured")
    return client


@router.get("/api/auth/spotify", status_code=302, response_class=RedirectResponse)
def start_spotify(
    request: Request, return_to: DashboardReturn | None = None
) -> RedirectResponse:
    if return_to is not None and request.app.state.spotify_client is None:
        return RedirectResponse(
            f"{DASHBOARD_URLS[return_to]}?spotify_error=spotify_not_configured", 302
        )
    client = _spotify(request)
    with request.app.state.account_lock:
        pending = request.app.state.spotify_authorization.begin(return_to)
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


def _spotify_return(
    pending: PendingAuthorization, client: SpotifyClient, error: str | None = None
) -> RedirectResponse:
    destination = "/api/connections"
    if pending.return_to is not None:
        query = urlencode(
            {"spotify_error": error} if error else {"spotify": "connected"}
        )
        destination = f"{DASHBOARD_URLS[pending.return_to]}?{query}"
    response = RedirectResponse(destination, 303)
    response.delete_cookie(
        STATE_COOKIE,
        path=CALLBACK_PATH,
        httponly=True,
        secure=client.redirect_uri.startswith("https:"),
        samesite="lax",
    )
    return response


def _complete_spotify_authorization(
    request: Request, client: SpotifyClient, verifier: str
) -> None:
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


@router.get(CALLBACK_PATH, status_code=303, response_class=RedirectResponse)
def spotify_callback(request: Request) -> RedirectResponse:
    client = _spotify(request)
    authorization = request.app.state.spotify_authorization
    states = request.query_params.getlist("state")
    if len(states) != 1:
        raise ApiError(400, "spotify_invalid_state")
    with request.app.state.account_lock:
        pending = authorization.consume(
            states[0], request.cookies.get(STATE_COOKIE, "")
        )
        try:
            _complete_spotify_authorization(request, client, pending.verifier)
        except (ApiError, SpotifyError, CredentialError) as exc:
            if pending.return_to is None:
                raise
            code = (
                "credentials_unavailable"
                if isinstance(exc, CredentialError)
                else exc.code
            )
            return _spotify_return(pending, client, code)
    return _spotify_return(pending, client)


def _load_tokens(connection: Connection) -> Tokens:
    try:
        return Tokens.model_validate_json(read_credentials(connection))
    except ValidationError:
        raise CredentialError("Invalid saved Spotify credentials") from None


class SpotifySession:
    def __init__(
        self, engine: Engine, client: SpotifyClient, connection: Connection
    ) -> None:
        self.engine = engine
        self.client = client
        self.connection_id = connection.id
        self.account_id = connection.external_user_id
        self.tokens = _load_tokens(connection)
        self.ciphertext = connection.encrypted_credentials

    def _checked_profile(self, access_token: str) -> Account:
        self._ensure_connected()
        account = self.client.profile(access_token)
        if account.account_id != self.account_id:
            raise ReauthorizationRequired
        return account

    def _save(self, tokens: Tokens) -> None:
        new_ciphertext = encrypt_credentials(tokens.model_dump_json().encode())
        # A disconnect or a new login during the request takes precedence.
        with (
            Session(self.engine) as session,
            session.begin(),
        ):
            saved_id = session.scalar(
                update(Connection)
                .where(
                    Connection.id == self.connection_id,
                    Connection.encrypted_credentials == self.ciphertext,
                )
                .values(encrypted_credentials=new_ciphertext)
                .returning(Connection.id)
            )
            if saved_id is None:
                raise ApiError(409, "connection_changed")
        self.tokens = tokens
        self.ciphertext = new_ciphertext

    def _refresh_profile(self) -> Account:
        self._ensure_connected()
        tokens = self.client.refresh(self.tokens)
        try:
            self._ensure_connected()
            account = self.client.profile(tokens.access_token)
        except SpotifyError:
            # Keep a rotated refresh token even if Spotify's profile endpoint fails.
            self._save(tokens)
            raise
        if account.account_id != self.account_id:
            raise ReauthorizationRequired
        self._save(tokens)
        return account

    def profile(self) -> Account:
        if self.tokens.expires_at > time():
            try:
                return self._checked_profile(self.tokens.access_token)
            except AccessTokenRejected:
                pass
        return self._refresh_profile()

    def get(
        self, path: str, params: dict[str, str], *, budget: RequestBudget | None = None
    ) -> httpx.Response:
        self._ensure_connected()
        if self.tokens.expires_at > time():
            try:
                return self.client.api_request(
                    "GET", path, self.tokens.access_token, params=params, budget=budget
                )
            except AccessTokenRejected:
                if budget is not None and budget.remaining <= 0:
                    raise
        self._refresh_profile()
        return self.client.api_request(
            "GET",
            path,
            self.tokens.access_token,
            params=params,
            budget=budget,
            after_refresh=True,
        )

    def _ensure_connected(self) -> None:
        with Session(self.engine) as session:
            ciphertext = session.scalar(
                select(Connection.encrypted_credentials).where(
                    Connection.id == self.connection_id,
                    Connection.external_user_id == self.account_id,
                )
            )
        if ciphertext != self.ciphertext:
            raise ApiError(409, "connection_changed")

    def liked_tracks_contains(self, uris: list[str]) -> list[bool]:
        response = self.get("/me/library/contains", _library_params(uris))
        try:
            saved = _SAVED_ITEMS.validate_json(response.content)
        except ValidationError:
            raise SpotifyError(
                502, "spotify_invalid_response", upstream_status=response.status_code
            ) from None
        if len(saved) != len(uris):
            raise SpotifyError(
                502, "spotify_invalid_response", upstream_status=response.status_code
            )
        return saved

    def _write(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json: dict[str, object] | None = None,
    ) -> httpx.Response:
        def send(after_refresh: bool = False) -> httpx.Response:
            self._ensure_connected()
            return self.client.api_request(
                method,
                path,
                self.tokens.access_token,
                params=params,
                json=json,
                after_refresh=after_refresh,
            )

        if self.tokens.expires_at > time():
            try:
                return send()
            except AccessTokenRejected:
                # A rejected request did not write. Refresh once and verify the account.
                pass
        self._refresh_profile()
        return send(after_refresh=True)

    def save_liked_tracks(self, uris: list[str]) -> None:
        self._write("PUT", "/me/library", params=_library_params(uris))

    def create_private_playlist(self, name: str, description: str | None) -> str:
        payload: dict[str, object] = {"name": name, "public": False}
        if description is not None:
            payload["description"] = description
        response = self._write("POST", "/me/playlists", json=payload)
        try:
            created = PlaylistIdentity.model_validate_json(response.content)
        except ValidationError:
            raise WriteOutcomeUnknown(
                502, upstream_status=response.status_code
            ) from None
        if response.status_code != 201 or created.public is True:
            raise WriteOutcomeUnknown(502, upstream_status=response.status_code)
        return created.id

    def verify_private_playlist(self, playlist_id: str) -> None:
        account = self.profile()
        if not account.id:
            raise SpotifyError(502, "spotify_invalid_response")
        response = self.get(
            f"/playlists/{playlist_id}", {"fields": "id,owner(id),public"}
        )
        try:
            playlist = PlaylistIdentity.model_validate_json(response.content)
        except ValidationError:
            raise SpotifyError(502, "spotify_invalid_response") from None
        if (
            playlist.id != playlist_id
            or playlist.public is not False
            or playlist.owner is None
            or playlist.owner.id != account.id
        ):
            raise ApiError(409, "spotify_playlist_not_owned_private")
        self._ensure_connected()

    def playlist_snapshot(self, playlist_id: str) -> str:
        response = self.get(f"/playlists/{playlist_id}", {"fields": "snapshot_id"})
        try:
            return PlaylistSnapshot.model_validate_json(response.content).snapshot_id
        except ValidationError:
            raise SpotifyError(
                502, "spotify_invalid_response", upstream_status=response.status_code
            ) from None

    def playlist_items_page(self, playlist_id: str, offset: int) -> "PlaylistItemsPage":
        response = self.get(
            f"/playlists/{playlist_id}/items",
            {
                "fields": "offset,total,next,items(item(uri))",
                "limit": str(PLAYLIST_PAGE_LIMIT),
                "offset": str(offset),
            },
        )
        try:
            return PlaylistItemsPage.model_validate_json(response.content)
        except ValidationError:
            raise SpotifyError(
                502, "spotify_invalid_response", upstream_status=response.status_code
            ) from None

    def reorder_playlist(
        self, playlist_id: str, start: int, length: int, before: int, snapshot: str
    ) -> str:
        response = self._write(
            "PUT",
            f"/playlists/{playlist_id}/items",
            json={
                "range_start": start,
                "range_length": length,
                "insert_before": before,
                "snapshot_id": snapshot,
            },
        )
        if response.status_code != 200:
            raise WriteOutcomeUnknown(502, upstream_status=response.status_code)
        try:
            return PlaylistSnapshot.model_validate_json(response.content).snapshot_id
        except ValidationError:
            raise WriteOutcomeUnknown(502) from None

    def add_playlist_items(
        self, playlist_id: str, uris: list[str], position: int
    ) -> str:
        if not 1 <= len(uris) <= PLAYLIST_ADD_LIMIT:
            raise ValueError("Invalid Spotify playlist batch size")
        response = self._write(
            "POST",
            f"/playlists/{playlist_id}/items",
            json={"uris": uris, "position": position},
        )
        if response.status_code != 201:
            raise WriteOutcomeUnknown(502, upstream_status=response.status_code)
        try:
            return PlaylistSnapshot.model_validate_json(response.content).snapshot_id
        except ValidationError:
            raise WriteOutcomeUnknown(
                502, upstream_status=response.status_code
            ) from None


class PlaylistSnapshot(BaseModel):
    snapshot_id: str = Field(min_length=1)


class PlaylistItemURI(BaseModel):
    uri: str


class PlaylistItemEntry(BaseModel):
    item: PlaylistItemURI | None


class PlaylistItemsPage(BaseModel):
    offset: int = Field(ge=0, strict=True)
    total: int = Field(ge=0, strict=True)
    next: str | None
    items: list[PlaylistItemEntry] = Field(max_length=PLAYLIST_PAGE_LIMIT)


class PlaylistOwner(BaseModel):
    id: str


class PlaylistIdentity(BaseModel):
    id: str = Field(pattern=PLAYLIST_ID_PATTERN)
    public: StrictBool | None = None
    owner: PlaylistOwner | None = None


_SAVED_ITEMS = TypeAdapter(list[StrictBool])


def _library_params(uris: list[str]) -> dict[str, str]:
    if not 1 <= len(uris) <= LIBRARY_BATCH_SIZE:
        raise ValueError("Invalid Spotify library batch size")
    return {"uris": ",".join(uris)}


@contextmanager
def open_spotify_read_session(
    engine: Engine,
    authorization: SpotifyAuthorization,
    client: SpotifyClient | None,
    connection_id: int,
) -> Iterator[SpotifySession]:
    if client is None:
        raise ApiError(503, "spotify_not_configured")
    with authorization.connection_lock(connection_id):
        with Session(engine) as session:
            connection = active_connection(session, connection_id)
            if connection.provider != PROVIDER:
                raise ApiError(404, "profile_not_available")
            reader = SpotifySession(engine, client, connection)
        yield reader


def spotify_read_session(
    connection_id: int, request: Request
) -> AbstractContextManager[SpotifySession]:
    state = request.app.state
    return open_spotify_read_session(
        state.database_engine,
        state.spotify_authorization,
        state.spotify_client,
        connection_id,
    )


@router.get("/api/connections/{connection_id}/profile")
def spotify_profile(connection_id: int, request: Request) -> ConnectionInfo:
    with spotify_read_session(connection_id, request) as reader:
        account = reader.profile()
    return ConnectionInfo(
        id=connection_id,
        provider=PROVIDER,
        external_user_id=account.account_id,
        display_name=account.display_name,
    )
