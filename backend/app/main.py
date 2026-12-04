import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.utils import is_body_allowed_for_status_code
from starlette.exceptions import HTTPException

from app.api.connections import router as connections_router
from app.api.errors import ApiError
from app.config import Settings
from app.database.credentials import CredentialError
from app.database.engine import create_database_engine
from app.logging_config import application_logging, logger
from app.providers import yandex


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
        app.state.settings = settings if settings is not None else Settings()
        engine = create_database_engine()
        app.state.database_engine = engine
        with application_logging(app.state.settings.log_level):
            logger.info("application_started")
            try:
                yield
            finally:
                engine.dispose()
                logger.info("application_stopped")

    app = FastAPI(title="MusicBridge", lifespan=lifespan)
    app.include_router(connections_router)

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
            return await call_next(request)
        except Exception:  # noqa: BLE001
            return error_response(500, "internal_error")

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/settings")
    def public_settings(request: Request) -> dict[str, int]:
        return {"app_port": request.app.state.settings.app_port}

    return app


app = create_app()
