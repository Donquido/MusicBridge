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

### Ручная проверка чтения и ISRC

Из `backend/` перезапустите API с текущим `.env` и прежним `ENCRYPTION_KEY`. Если запускаете новую установку, сначала примените миграцию из раздела «Хранение данных».

```sh
uv sync --locked
uv run --locked --env-file ../.env python -m app
```

1. Откройте [Swagger](http://127.0.0.1:8080/docs) и проверьте `GET /health` и `GET /api/connections`. Возьмите числовой `id` каждой строки по полю `provider`. В примере ниже `1` — Яндекс Музыка, `2` — Spotify. Если подключений ещё нет, воспользуйтесь инструкциями выше.
2. Проверьте `GET /api/connections/1/collections` и `GET /api/connections/2/profile` с вашими ID. Сверьте коллекции и имя профиля с тем, что видите в сервисах. При истёкшем access token профиль использует автоматическое обновление. Если видите `spotify_reauthorize`, повторите OAuth.
3. Вызовите в Swagger `GET /api/diagnostics/read-probe` или выполните команду ниже. Для первого прогона можно указать `sample_size=5` и `search_limit=3`. Для замера ISRC используйте 50–100 исходных треков и 20–50 поисковых примеров. `yandex_collection_id=liked_tracks` берёт лайки. Для пользовательского плейлиста передайте его `id` из списка коллекций Яндекса.
4. Чтобы проверить чтение приватного плейлиста Spotify, повторите запрос с `spotify_playlist_id`. Возьмите ID уже существующего собственного приватного плейлиста из `spotify.private_playlists_first_page` или из URL после `/playlist/` до знака `?`. В `playlist_preview` будут первые пять позиций или меньше, если плейлист короче.

```sh
curl -fsS --get 'http://127.0.0.1:8080/api/diagnostics/read-probe' \
  --data 'yandex_connection_id=1' \
  --data 'spotify_connection_id=2' \
  --data 'yandex_collection_id=liked_tracks' \
  --data 'sample_size=50' \
  --data 'search_limit=20'
```

Как читать ответ:

- `yandex.library_version` фиксирует версию библиотеки. `sample_count` — фактический размер выборки уникальных ID. Сравните `isrc_in_collection` и `isrc_after_lookup`. `metadata_lookup_count` показывает, сколько треков потребовали запроса полных метаданных, а `metadata_found_count` — для скольких из них метаданные вернулись. Большой прирост указывает, что пакетная дозагрузка может дать пользу для поиска по ISRC.
- В `spotify.searches` сравните исходный ISRC с `external_ids_isrc` кандидатов, их исполнителями и длительностью. Прототип в первую очередь проверяет треки с ISRC и переходит к поиску по названию и исполнителю, если код отсутствует или выдача по нему не дала кандидата с тем же ISRC без явных ограничений. Ссылка `url` открывает результат в Spotify. [Поиск Spotify](https://developer.spotify.com/documentation/web-api/reference/search)
- `spotify.library_contains` показывает, сохранены ли до пяти найденных URI в библиотеке. `false` — корректный результат чтения. В `spotify.checks` видны итоговые HTTP-статусы и коды ошибок. При `spotify_rate_limited` ориентируйтесь на `retry_after`. Если `stopped=true`, отчёт частичный. [Проверка сохранённых треков](https://developer.spotify.com/documentation/web-api/reference/check-library-contains)

Отчёт возвращается в JSON и не сохраняется в базе. Прототип читает обе медиатеки. При необходимости Spotify-токен обновляется обычным OAuth-запросом. У SDK Яндекса пакетный запрос `POST /tracks` читает метаданные. Результаты реального замера заполненности ISRC пока не получены. Тесты на моках проверяют обе формы ответа Яндекса, выдачу по ISRC с полем `external_ids.isrc` и без него, текстовый поиск, чтение приватного плейлиста и проверку сохранённых треков.

### Снимок коллекций Яндекс Музыки

Примените `alembic upgrade head` перед запуском. Ревизия `0002` добавляет `migrations`, `tracks`, `playlists` и `playlist_items`. Базы со старой полной `0001` сохраняют свои таблицы и строки. Для таких баз обновляется схема позиций, чтобы хранить ID исходного альбома и недоступные позиции без ID трека.

В [Swagger](http://127.0.0.1:8080/docs) откройте `POST /api/migrations`. Укажите числовые ID подключений из `GET /api/connections` и ID нужных плейлистов из списка коллекций Яндекса. Пример запроса для лайков и двух плейлистов:

```json
{
  "source_connection_id": 1,
  "target_connection_id": 2,
  "include_likes": true,
  "playlist_ids": ["7", "8"]
}
```

Для всех пользовательских плейлистов передайте `all_playlists: true` и опустите `playlist_ids`. Чтобы выгрузить только лайки, передайте `include_likes: true` без плейлистов.

- `POST /api/migrations` читает источник синхронно и возвращает `201` после сохранения полного снимка. Состояние `CREATED` означает, что снимок готов для будущего сопоставления.
- `GET /api/migrations/{id}` показывает выбор и количество позиций по коллекциям. В `GET /api/migrations/{id}/tracks?playlist_id=<id>&offset=0&limit=50` используйте локальный ID коллекции из ответа. Позиции начинаются с нуля, дата хранится в UTC, недоступные позиции отмечены `available: false`.
- Список позиций читается целиком из представления коллекции, метаданные запрашиваются пакетами по 50 ID. Это размер запроса, у размера коллекции лимита приложения нет. Если Яндекс сообщил о большем числе позиций или вернул маркер продолжения без полной выдачи, запрос возвращает `yandex_incomplete_collection` и откатывает снимок. Методы чтения не меняют медиатеку. [Документация yandex-music](https://ym.marshal.dev/yandex_music._client.playlists/)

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
