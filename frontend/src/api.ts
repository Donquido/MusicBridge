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

export interface History {
  total: number;
  offset: number;
  active: Migration | null;
  items: Migration[];
}

export interface SourceSelection {
  source_connection_id: number;
  target_connection_id: number;
  include_likes: boolean;
  copy_likes_to_playlist: boolean;
  all_playlists: boolean;
  playlist_ids: string[];
}

const errors: Record<string, string> = {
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
  validation_error: "Проверь введённые данные.",
};

export function errorMessage(code: string | undefined) {
  return code
    ? (errors[code] ?? "Запрос не выполнен. Попробуй ещё раз.")
    : "Проверь, что backend запущен, и попробуй ещё раз.";
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, { ...init, cache: "no-store" });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new Error(errorMessage(body?.error?.code));
  }
  return response.json();
}

function post<T>(path: string, body?: unknown) {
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
