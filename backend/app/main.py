import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.utils import is_body_allowed_for_status_code
from starlette.exceptions import HTTPException

from app.config import Settings
from app.logging_config import application_logging, logger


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
        with application_logging(app.state.settings.log_level):
            logger.info("application_started")
            try:
                yield
            finally:
                logger.info("application_stopped")

    app = FastAPI(title="MusicBridge", lifespan=lifespan)

    @app.exception_handler(HTTPException)
    async def http_error(_request: Request, exc: HTTPException) -> Response:
        return error_response(exc.status_code, "http_error", exc.headers)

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
