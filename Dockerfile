FROM node:24-bookworm-slim AS frontend-build
WORKDIR /build
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build -- --mode embedded

FROM python:3.13-slim-bookworm AS backend-build
COPY --from=ghcr.io/astral-sh/uv:0.11.29 /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy
WORKDIR /app
COPY backend/pyproject.toml backend/uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

FROM python:3.13-slim-bookworm
ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    APP_HOST=0.0.0.0 \
    APP_PORT=8080 \
    DATABASE_URL=sqlite:////data/musicbridge.db
RUN groupadd --gid 10001 musicbridge \
    && useradd --uid 10001 --gid musicbridge --no-create-home --shell /usr/sbin/nologin musicbridge \
    && install -d -m 0750 -o musicbridge -g musicbridge /data

WORKDIR /app
COPY --from=backend-build /app/.venv ./.venv
COPY backend/app ./app
COPY backend/alembic.ini ./alembic.ini
COPY backend/migrations ./migrations
COPY --from=frontend-build /build/dist ./static

USER 10001:10001
EXPOSE 8080
CMD ["/bin/sh", "-c", "python -m alembic upgrade head && exec python -m app"]
