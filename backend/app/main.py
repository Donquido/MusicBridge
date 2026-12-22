import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from threading import Lock

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.utils import is_body_allowed_for_status_code
from starlette.exceptions import HTTPException

from app.api.connections import router as connections_router
from app.api.errors import ApiError
from app.api.explicit import router as explicit_router
from app.api.matches import router as matches_router
from app.api.migrations import router as migrations_router
from app.api.read_probe import router as read_probe_router
from app.api.reports import router as reports_router
from app.api.spotify_auth import SpotifyAuthorization, open_spotify_read_session
from app.api.spotify_auth import router as spotify_router
from app.config import Settings
from app.database.credentials import CredentialError
from app.database.engine import create_database_engine
from app.logging_config import application_logging, logger
from app.providers import spotify, yandex
from app.services.migration_worker import MigrationWorker

FRONTEND_DIR = Path(__file__).resolve().parents[1] / "static"


def error_response(
    status_code: int,
    code: str,
    headers: dict[str, str] | None = None,
) -> Response:
    level = logging.ERROR if status_code >= 500 else logging.WARNING
    logger.log(level, code, extra={"status_code": status_code})
    if not is_body_allowed_for_status_code(status_code):
        return Response(status_code=status_code, headers=headers)
    return JSONResponse(
        {"error": {"code": code}},
        status_code=status_code,
        headers=headers,
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        config = settings if settings is not None else Settings()
        app.state.settings = config
        engine = create_database_engine()
        app.state.database_engine = engine
        with (
            httpx.Client(timeout=config.http_timeout) as http,
            application_logging(config.log_level),
        ):
            app.state.account_lock = Lock()
            app.state.yandex_read_lock = Lock()
            app.state.spotify_authorization = SpotifyAuthorization()
            app.state.spotify_client = (
                spotify.SpotifyClient(
                    config.spotify_client_id,
                    config.spotify_callback_url,
                    http,
                    max_retries=config.http_max_retries,
                )
                if config.spotify_client_id
                else None
            )
            worker = MigrationWorker(
                engine,
                config,
                partial(
                    open_spotify_read_session,
                    engine,
                    app.state.spotify_authorization,
                    app.state.spotify_client,
                ),
            )
            app.state.migration_worker = worker
            try:
                worker.start()
                logger.info("application_started")
                yield
            finally:
                worker.close()
                engine.dispose()
                logger.info("application_stopped")

    app = FastAPI(title="MusicBridge", lifespan=lifespan)
    app.include_router(connections_router)
    app.include_router(spotify_router)
    app.include_router(read_probe_router)
    app.include_router(migrations_router)
    app.include_router(matches_router)
    app.include_router(explicit_router)
    app.include_router(reports_router)

    @app.exception_handler(HTTPException)
    async def http_error(_request: Request, exc: HTTPException) -> Response:
        code = exc.code if isinstance(exc, ApiError) else "http_error"
        return error_response(exc.status_code, code, exc.headers)

    @app.exception_handler(yandex.InvalidTokenError)
    async def invalid_yandex_token(
        _request: Request, _exc: yandex.InvalidTokenError
    ) -> Response:
        return error_response(401, "yandex_invalid_token")

    @app.exception_handler(yandex.ProviderTimeoutError)
    async def yandex_timeout(
        _request: Request, _exc: yandex.ProviderTimeoutError
    ) -> Response:
        return error_response(504, "yandex_timeout")

    @app.exception_handler(yandex.ProviderError)
    async def yandex_error(_request: Request, _exc: yandex.ProviderError) -> Response:
        return error_response(502, "yandex_unavailable")

    @app.exception_handler(spotify.SpotifyError)
    async def spotify_error(_request: Request, exc: spotify.SpotifyError) -> Response:
        headers = (
            {"Retry-After": str(exc.retry_after)}
            if exc.retry_after is not None
            else None
        )
        return error_response(exc.status_code, exc.code, headers)

    @app.exception_handler(CredentialError)
    async def credentials_error(_request: Request, _exc: CredentialError) -> Response:
        return error_response(503, "credentials_unavailable")

    @app.exception_handler(RequestValidationError)
    async def validation_error(
        _request: Request, _exc: RequestValidationError
    ) -> Response:
        return error_response(422, "validation_error")

    @app.middleware("http")
    async def handle_unexpected_error(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        # Keep exceptions raised by handlers out of the server's traceback logs.
        try:
            response = await call_next(request)
        except Exception:  # noqa: BLE001
            response = error_response(500, "internal_error")
        if request.url.path in {"/api/auth/spotify", spotify.CALLBACK_PATH}:
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/settings")
    def public_settings(request: Request) -> dict[str, int]:
        return {"app_port": request.app.state.settings.app_port}

    index = FRONTEND_DIR / "index.html"
    if index.is_file():
        app.mount(
            "/assets", StaticFiles(directory=FRONTEND_DIR / "assets"), name="assets"
        )

        @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
        def frontend() -> FileResponse:
            return FileResponse(index, headers={"Cache-Control": "no-cache"})

    return app


app = create_app()
