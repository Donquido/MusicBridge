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

### Хранение данных

Из `backend/` примените начальную схему к файловой SQLite.

```sh
uv run --locked --env-file ../.env alembic upgrade head
uv run --locked --env-file ../.env alembic current
```

`DATABASE_URL` по умолчанию указывает на `sqlite:///./musicbridge.db` относительно текущего каталога. Для своего пути заранее создайте каталог базы. SQLite использует WAL и проверяет внешние ключи. Команды Alembic выполняются отдельно от запуска API.

На пустой базе ревизия `0001` создаёт только `connections` и служебную таблицу Alembic. Если прежняя `0001` уже применена, `upgrade head` сохраняет её таблицы и данные. `alembic check` учитывает это различие. Откат до `base` разрешён только при отсутствии других прикладных таблиц.

Перед сохранением токенов задайте `ENCRYPTION_KEY` в окружении или корневом `.env`. Сгенерируйте ключ один раз и храните отдельно от SQLite. Команда из `backend/` выводит новый ключ для переноса в `.env`.

```sh
uv run --locked python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

В транзакции `Session(engine)` используйте `create_connection(..., credentials=...)` для шифрования и сохранения байтов. `get_connection(...)` читает сведения об аккаунте, а `read_credentials(connection)` расшифровывает данные с тем же ключом. Alembic работает без ключа. Прежние байты в `encrypted_credentials` сохраняются как есть. Прочитать их можно, если они уже в формате Fernet и доступен исходный ключ. При ошибке расшифровки запись остаётся в базе.

### Яндекс Музыка

Примените миграцию и задайте `ENCRYPTION_KEY`, затем запустите backend. В [OpenAPI](http://127.0.0.1:8080/docs) откройте `POST /api/connections/yandex` и передайте полученный для своего аккаунта OAuth-токен Яндекс Музыки в поле `token`. Ответ содержит данные проверенного аккаунта и его локальный ID. Повторное подключение тем же аккаунтом заменяет сохранённый токен.

- `GET /api/connections` показывает активные подключения.
- `GET /api/connections/{id}/collections` показывает пользовательские плейлисты и отдельный пункт «Мне нравится». Содержимое коллекций на этом этапе не загружается.
- `DELETE /api/connections/{id}` очищает сохранённый токен и отключает аккаунт. Этот запрос выполняется локально.

Код `yandex_invalid_token` означает, что требуется действующий токен. При `yandex_timeout` можно повторить запрос. При `credentials_unavailable` проверьте `ENCRYPTION_KEY`.

### Spotify

Укажите `SPOTIFY_CLIENT_ID` в корневом `.env` и добавьте в настройки приложения Spotify точный redirect URI. Для порта 8080 по умолчанию это `http://127.0.0.1:8080/api/auth/spotify/callback`. При необходимости задайте другой URI через `SPOTIFY_REDIRECT_URI`. Нужны применённая миграция и действующий `ENCRYPTION_KEY`.

Откройте в браузере `http://127.0.0.1:8080/api/auth/spotify` и подтвердите четыре запрошенных разрешения. После callback браузер откроет список подключений.

- `GET /api/connections/{id}/profile` читает профиль Spotify и при необходимости обновляет токены.
- `DELETE /api/connections/{id}` локально удаляет оба токена и сведения профиля Spotify.
- При `spotify_reauthorize` снова откройте ссылку авторизации.

`HTTP_TIMEOUT` задаёт таймаут HTTPX в секундах, `HTTP_MAX_RETRIES` — количество дополнительных попыток для безопасных запросов чтения. По умолчанию это 30 секунд и 3 повтора. При обычном `429` повторы учитывают `Retry-After`. Если ждать нужно больше 5 секунд или бюджет повторов исчерпан, API возвращает `spotify_rate_limited` и заголовок `Retry-After`. Исчерпание квоты возвращает `spotify_quota_exceeded` сразу. Для операций записи и обмена OAuth-токенов автоматические повторы отключены.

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
