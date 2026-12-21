export type Provider = "yandex" | "spotify";

export interface Connection {
  id: number;
  provider: Provider;
  external_user_id: string;
  display_name: string | null;
}

export interface Collection {
  id: string;
  kind: "liked_tracks" | "playlist";
  title: string;
  description: string | null;
  track_count?: number | null;
}

export interface Migration {
  id: number;
  status: string;
  created_at: string;
  completed_at: string | null;
}

export type MigrationAction = "pause" | "resume" | "cancel" | "retry";

export interface SpotifyUsage {
  search_passes?: Record<string, number>;
  total: number;
  historical_estimate: number | null;
  operations: Record<
    "search" | "manual" | "library" | "write" | "verify" | "oauth",
    number
  >;
  retries: number;
  after_refresh: number;
  rate_limited: number;
  quota_exceeded: number;
  cache_hits: number;
  mapping_hits?: number;
  positions: number;
  unique_tracks: number;
  processed_tracks: number;
  searched_tracks: number;
  searches_per_track: number | null;
  distribution: Record<string, number>;
}

export interface MigrationProgress {
  playlist_conflict?: {
    name: string;
    target_id: string;
    expected_count: number;
    actual_count: number;
    position: number | null;
    expected: string | null;
    actual: string | null;
  };
  staged_enabled?: boolean;
  staged_revision?: number;
  search?: {
    pass_number: number;
    extended_remaining: number;
    deferred: boolean;
    exhausted: number;
  } | null;
  quota_auto_resume?: boolean;
  auto_resume_pending?: boolean;
  spotify_usage?: SpotifyUsage;
  id: number;
  status: string;
  phase: string;
  error: string | null;
  resume_at: string | null;
  current_track: { title: string; artists: string[] } | null;
  total: number | null;
  processed: number;
  counts: Record<string, number>;
  import_counts: {
    added: number;
    already_present: number;
    skipped: number;
    not_found: number;
    errors: number;
    pending: number;
  } | null;
}

export interface History {
  total: number;
  offset: number;
  active: Migration | null;
  items: Migration[];
}

export interface CachePreview {
  eligible: number;
  conflicts: number;
  token: string;
}

export interface LikeCopy {
  id: number;
  migration_id: number;
  name: string;
  target_id: string;
}
export interface SourceSelection {
  restore_removed_likes?: boolean;
  reuse_likes_playlist_id?: number;
  market?: string;
  defer_extended: boolean;
  quota_auto_resume: boolean;
  source_connection_id: number;
  target_connection_id: number;
  include_likes: boolean;
  copy_likes_to_playlist: boolean;
  all_playlists: boolean;
  playlist_ids: string[];
}

const errors: Record<string, string> = {
  like_copy_unavailable:
    "Эта копия больше недоступна. Обнови список назначений.",
  like_copy_conflict:
    "Состав или порядок прежней копии расходится с текущим списком. Проверь черновик или запусти перенос с новой копией. Старый плейлист останется без изменений.",
  cache_preview_changed: "История изменилась. Проверь её ещё раз.",
  yandex_invalid_token:
    "Токен Яндекс Музыки недействителен. Получи новый токен и попробуй снова.",
  yandex_timeout: "Яндекс Музыка долго отвечает. Попробуй ещё раз.",
  yandex_unavailable: "Яндекс Музыка сейчас недоступна.",
  spotify_authorization_denied: "Доступ к Spotify не был подтверждён.",
  spotify_not_configured: "В настройках backend нужен Spotify Client ID.",
  spotify_missing_scopes:
    "Spotify не выдал все нужные разрешения. Подключи аккаунт ещё раз.",
  spotify_reauthorize: "Подключи аккаунт Spotify заново.",
  spotify_access_denied:
    "Spotify не разрешил доступ. Проверь настройки приложения и список разрешённых аккаунтов.",
  credentials_unavailable: "Проверь ключ шифрования в настройках backend.",
  migration_schema_unavailable:
    "Сначала обнови локальную базу данных через Alembic.",
  migration_already_active:
    "Уже есть активная миграция. Запуск станет доступен, когда она завершится.",
  connection_not_found:
    "Это подключение больше недоступно. Обнови список аккаунтов.",
  migration_not_found: "Миграция не найдена.",
  migration_invalid_transition:
    "Состояние миграции изменилось. Проверь доступные действия.",
  migration_waiting: "Продолжение станет доступно после окончания ожидания.",
  migration_internal_error:
    "Приложение прервало обработку из-за внутренней ошибки.",
  spotify_rate_limited: "Spotify ограничил частоту запросов.",
  spotify_search_budget_exhausted:
    "Лимит попыток исчерпан из-за ошибок Spotify.",
  search_source_changed: "Данные запроса изменились. Проверь трек вручную.",
  spotify_quota_exceeded: "Квота Spotify исчерпана.",
  spotify_timeout: "Spotify не ответил вовремя.",
  spotify_unavailable: "Spotify сейчас недоступен.",
  spotify_playlist_creation_unknown:
    "Spotify не подтвердил создание плейлиста. Требуется ручное разрешение.",
  playlist_order_changed:
    "Порядок уже изменился. Обнови список перед следующей правкой.",
  playlist_order_unapplied:
    "Сначала подтверди перестановку в Spotify или отмени черновик в окне порядка.",
  playlist_order_pending: "Сначала проверь результат предыдущей перестановки.",
  playlist_order_unavailable:
    "Spotify не разрешил перестановку. Черновик сохранён для просмотра.",
  spotify_playlist_content_conflict:
    "Содержимое плейлиста изменилось. Импорт приостановлен.",
  yandex_incomplete_collection: "Яндекс Музыка вернула неполную коллекцию.",
  match_not_found: "Результат сопоставления больше недоступен.",
  match_candidate_not_found: "Кандидат больше недоступен. Обнови список.",
  match_version_conflict:
    "Решение уже изменилось. Обнови данные и проверь новый выбор.",
  migration_review_unavailable:
    "Статус задачи изменился. Обнови страницу проверки.",
  spotify_track_reference_required: "Вставь ссылку или URI трека Spotify.",
  spotify_track_unavailable: "Этот трек недоступен в Spotify.",
  match_already_imported:
    "Трек уже перенесён. Его нельзя изменить в этой миграции.",
  staged_import_disabled: "Поэтапный импорт выключен.",
  import_preview_changed:
    "План изменился. Проверь обновлённую сводку перед подтверждением.",
  import_already_confirmed: "Миграция уже подтверждена.",
  import_plan_blocked: "В сводке есть причины, мешающие импорту.",
  validation_error: "Проверь введённые данные.",
};

export function errorMessage(code: string | undefined) {
  return code
    ? (errors[code] ?? "Запрос не выполнен. Попробуй ещё раз.")
    : "Проверь, что backend запущен, и попробуй ещё раз.";
}

export class ApiRequestError extends Error {
  constructor(
    public readonly status: number,
    message: string,
    public readonly code?: string,
    public readonly updatedMatchIds?: number[],
  ) {
    super(message);
  }
}

export async function requestResponse(
  path: string,
  init?: RequestInit,
): Promise<Response> {
  const response = await fetch(path, { ...init, cache: "no-store" });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    const code = body?.error?.code;
    throw new ApiRequestError(
      response.status,
      errorMessage(code),
      code,
      body?.updated_match_ids,
    );
  }
  return response;
}

export async function request<T>(path: string, init?: RequestInit): Promise<T> {
  return (await requestResponse(path, init)).json();
}

export function post<T>(path: string, body?: unknown) {
  return request<T>(path, {
    method: "POST",
    ...(body === undefined
      ? {}
      : {
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        }),
  });
}

export const api = {
  likeCopies: (source: number, target: number, signal: AbortSignal) =>
    request<LikeCopy[]>(
      `/api/migrations/like-copies?source=${source}&target=${target}`,
      { signal },
    ),
  cacheHistory: (
    source: number,
    target: number,
    market: string,
    token?: string,
  ) =>
    post<CachePreview>(
      token ? "/api/match-cache/apply" : "/api/match-cache/preview",
      {
        source_connection_id: source,
        target_connection_id: target,
        market,
        token,
      },
    ),
  connections: (signal: AbortSignal) =>
    request<Connection[]>("/api/connections", { signal }),
  connectYandex: (token: string) =>
    post<Connection>("/api/connections/yandex", { token }),
  collections: (id: number, signal: AbortSignal) =>
    request<Collection[]>(`/api/connections/${id}/collections`, { signal }),
  history: (offset: number, limit: number, signal: AbortSignal) =>
    request<History>(`/api/migrations?offset=${offset}&limit=${limit}`, {
      signal,
    }),
  progress: (id: number, signal: AbortSignal) =>
    request<MigrationProgress>(`/api/migrations/${id}/progress`, { signal }),
  enableTwoPass: (id: number) =>
    post<unknown>(`/api/migrations/${id}/two-pass`, { defer_extended: true }),
  setQuotaAutoResume: (id: number, enabled: boolean) =>
    post<{ quota_auto_resume: boolean; auto_resume_pending: boolean }>(
      `/api/migrations/${id}/quota-auto-resume`,
      { enabled },
    ),
  migrationAction: (id: number, action: MigrationAction) =>
    post<Pick<MigrationProgress, "status" | "resume_at" | "error">>(
      `/api/migrations/${id}/${action}`,
    ),
  create: (selection: SourceSelection) =>
    post<{ id: number }>("/api/migrations", selection),
  start: (id: number) => post<{ id: number }>(`/api/migrations/${id}/start`),
};

export function describeConnection(connection: Connection) {
  return connection.display_name || connection.external_user_id;
}

export function asMessage(error: unknown) {
  return error instanceof TypeError
    ? errorMessage(undefined)
    : error instanceof Error
      ? error.message
      : errorMessage("unknown");
}
