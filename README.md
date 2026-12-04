# MusicBridge

Локальное приложение для переноса коллекций из Яндекс Музыки в Spotify. Сейчас доступны базовый API и стартовая страница.

## Backend

Нужны uv и Python 3.13. Команды для запуска из корня проекта.

```sh
cp -n .env.example .env
cd backend
uv sync --locked
uv run --locked --env-file ../.env python -m app
```

С примером конфигурации API слушает `127.0.0.1:8080`. Укажите обязательный `APP_PORT` в диапазоне от 1 до 65535 в окружении или корневом `.env`. `LOG_LEVEL` задаёт уровень JSON-логов, по умолчанию `INFO`. [Проверка работы](http://127.0.0.1:8080/health) · [OpenAPI](http://127.0.0.1:8080/docs)

Команды сборки и проверок из `backend/`.

```sh
uv build
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked pytest
```

## Frontend

Нужны Node.js 22.13+ в ветке 22 или Node.js 24 и npm. Команды для запуска из корня проекта.

```sh
cd frontend
npm ci
npm run dev
```

Стартовая страница открывается по адресу `http://127.0.0.1:5173`. Для сборки, просмотра собранной версии и проверок из `frontend/` доступны следующие команды.

```sh
npm run build
npm run preview
npm run lint
npm run format:check
```
