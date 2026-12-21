import { ArrowRight, Heart, ListMusic, LockKeyhole, Plus } from "lucide-react";
import { useEffect, useState, type FormEvent } from "react";
import {
  api,
  asMessage,
  describeConnection,
  type CachePreview,
  type Collection,
  type LikeCopy,
  type Connection,
} from "./api";
import { Notice } from "./accounts";
import { Button } from "./components/ui/button";
import { Card } from "./components/ui/card";

export function NewMigration({
  connections,
  onStarted,
}: {
  connections: Connection[];
  onStarted: (id: number) => void;
}) {
  const sources = connections.filter((item) => item.provider === "yandex");
  const targets = connections.filter((item) => item.provider === "spotify");
  const [sourceChoice, selectSource] = useState<number>();
  const [targetChoice, selectTarget] = useState<number>();
  const source = sources.find((item) => item.id === sourceChoice) ?? sources[0];
  const target = targets.find((item) => item.id === targetChoice) ?? targets[0];
  const [catalog, setCatalog] = useState<{
    id: number;
    items: Collection[];
  } | null>(null);
  const [catalogFailure, setCatalogFailure] = useState("");
  const [catalogAttempt, setCatalogAttempt] = useState(0);
  const [includeLikes, setLikes] = useState(false);
  const [deferExtended, setDeferExtended] = useState(false);
  const [market, setMarket] = useState("");
  const [cacheBusy, setCacheBusy] = useState(false);
  const [autoResume, setAutoResume] = useState(false);
  const [restore, setRestore] = useState(false);
  const [reuse, setReuse] = useState<number>();
  const [copies, setCopies] = useState<LikeCopy[]>([]);
  const [copyError, setCopyError] = useState("");
  const [likeCopy, setLikeCopy] = useState(false);
  const [allPlaylists, setAll] = useState(false);
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [draftId, setDraft] = useState<number>();
  const [failure, setFailure] = useState("");

  const canLoadCollections = Boolean(source && target);

  useEffect(() => {
    if (!source || !canLoadCollections) return;
    const controller = new AbortController();
    const id = source.id;
    api.collections(id, controller.signal).then(
      (items) => setCatalog({ id, items }),
      (error: unknown) => {
        if (!controller.signal.aborted) setCatalogFailure(asMessage(error));
      },
    );
    return () => controller.abort();
  }, [source, canLoadCollections, catalogAttempt]);

  useEffect(() => {
    if (!source || !target || !likeCopy) return;
    const controller = new AbortController();
    api.likeCopies(source.id, target.id, controller.signal).then(
      (result) => {
        if (!controller.signal.aborted) setCopies(result);
      },
      (error) => {
        if (!controller.signal.aborted) setCopyError(asMessage(error));
      },
    );
    return () => controller.abort();
  }, [source, target, likeCopy]);

  function resetChoices() {
    setReuse(undefined);
    setCopies([]);
    setCopyError("");
    setRestore(false);
  }

  if (!source || !target) {
    return (
      <Card className="empty-card">
        <LinkIllustration />
        <h2>Подключи оба аккаунта</h2>
        <p className="muted">
          Яндекс Музыка нужен как источник, Spotify как назначение.
        </p>
        <Button asChild>
          <a href="#overview">
            К подключениям
            <ArrowRight aria-hidden />
          </a>
        </Button>
      </Card>
    );
  }

  const items = catalog?.id === source.id ? catalog.items : null;
  const likes = items?.find((item) => item.kind === "liked_tracks");
  const playlists = items?.filter((item) => item.kind === "playlist") ?? [];
  const selected = allPlaylists
    ? playlists
    : playlists.filter((item) => selectedIds.includes(item.id));
  const moveLikes = Boolean(likes && includeLikes);
  const hasSelection = moveLikes || selected.length > 0;

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!source || !target || cacheBusy || busy || (!draftId && !hasSelection))
      return;
    setFailure("");
    setBusy(true);
    try {
      let id = draftId;
      if (!id) {
        const migration = await api.create({
          ...(market ? { market } : {}),
          source_connection_id: source.id,
          target_connection_id: target.id,
          quota_auto_resume: autoResume,
          defer_extended: deferExtended,
          include_likes: moveLikes,
          ...(moveLikes && restore ? { restore_removed_likes: true } : {}),
          ...(moveLikes && likeCopy && reuse
            ? { reuse_likes_playlist_id: reuse }
            : {}),
          copy_likes_to_playlist: moveLikes && likeCopy,
          all_playlists: allPlaylists && selected.length > 0,
          playlist_ids: allPlaylists
            ? []
            : selected.map((playlist) => playlist.id),
        });
        id = migration.id;
        setDraft(id);
      }
      await api.start(id);
      onStarted(id);
    } catch (error) {
      setFailure(asMessage(error));
    } finally {
      setBusy(false);
    }
  }

  function changeSource(id: number) {
    selectSource(id);
    resetChoices();
    setCatalog(null);
    setCatalogFailure("");
    setLikes(false);
    setLikeCopy(false);
    setAll(false);
    setSelectedIds([]);
  }

  return (
    <form className="migration-grid" onSubmit={submit}>
      <div className="form-column">
        <Card className="form-card">
          <h2>Направление</h2>
          <div className="direction-select">
            <label htmlFor="source">
              Яндекс Музыка
              <select
                id="source"
                disabled={busy || cacheBusy || Boolean(draftId)}
                value={source.id}
                onChange={(e) => changeSource(Number(e.target.value))}
              >
                {sources.map((item) => (
                  <option key={item.id} value={item.id}>
                    {describeConnection(item)}
                  </option>
                ))}
              </select>
            </label>
            <ArrowRight size={20} aria-hidden />
            <label htmlFor="target">
              Spotify
              <select
                id="target"
                disabled={busy || cacheBusy || Boolean(draftId)}
                value={target.id}
                onChange={(e) => {
                  selectTarget(Number(e.target.value));
                  resetChoices();
                  setMarket("");
                }}
              >
                {targets.map((item) => (
                  <option key={item.id} value={item.id}>
                    {describeConnection(item)}
                  </option>
                ))}
              </select>
            </label>
          </div>
          <label>
            Страна аккаунта Spotify для кеша (необязательно)
            <input
              className="block rounded-md border p-2 mt-1"
              placeholder="Например, DE"
              value={market}
              maxLength={2}
              pattern="[A-Z]{2}"
              onChange={(event) => setMarket(event.target.value.toUpperCase())}
              disabled={busy || cacheBusy || Boolean(draftId)}
            />
          </label>
          <p className="small muted">
            Сохранённые совпадения используются автоматически. При смене страны
            укажи новый двухбуквенный код. Без кода кеш привязан только к паре
            аккаунтов.
          </p>
          <HistoryCache
            key={JSON.stringify([source.id, target.id, market])}
            source={source.id}
            target={target.id}
            market={market}
            disabled={
              busy ||
              cacheBusy ||
              Boolean(draftId) ||
              Boolean(market && !/^[A-Z]{2}$/.test(market))
            }
            setBusy={setCacheBusy}
          />
        </Card>
        <Card className="form-card">
          <h2>Коллекции</h2>
          {catalogFailure && (
            <div className="stack">
              <Notice message={catalogFailure} />
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => {
                  setCatalogFailure("");
                  setCatalogAttempt((attempt) => attempt + 1);
                }}
              >
                Загрузить ещё раз
              </Button>
            </div>
          )}
          {!items && !catalogFailure && (
            <p role="status" className="muted">
              Загружаем коллекции…
            </p>
          )}
          {items && (
            <fieldset disabled={busy || Boolean(draftId)}>
              {likes && (
                <div className="likes-block">
                  <label className="choice">
                    <input
                      type="checkbox"
                      checked={includeLikes}
                      onChange={(event) => {
                        setLikes(event.target.checked);
                        if (!event.target.checked) {
                          setLikeCopy(false);
                          resetChoices();
                        }
                      }}
                    />
                    <Heart size={17} aria-hidden />
                    <span>{likes.title}</span>
                  </label>
                  {moveLikes && (
                    <>
                      <p className="small muted">
                        Сравним свежие лайки с историей этих аккаунтов. Уже
                        перенесённые треки проверим в Spotify. Удалять треки не
                        будем.
                      </p>
                      <label className="choice secondary-choice">
                        <input
                          type="checkbox"
                          checked={restore}
                          onChange={(event) => setRestore(event.target.checked)}
                        />
                        Восстановить в Spotify ранее перенесённые лайки, которые
                        я снял
                      </label>
                      <label className="choice secondary-choice">
                        <input
                          type="checkbox"
                          checked={likeCopy}
                          onChange={(event) => {
                            setLikeCopy(event.target.checked);
                            setReuse(undefined);
                          }}
                        />
                        <span>Добавить лайки в приватный плейлист</span>
                      </label>
                      {likeCopy && copyError && <Notice message={copyError} />}
                      {likeCopy && copies.length > 0 && (
                        <label className="copy-destination">
                          Назначение для копии
                          <select
                            value={reuse ?? ""}
                            onChange={(e) =>
                              setReuse(Number(e.target.value) || undefined)
                            }
                          >
                            <option value="">Создать новый плейлист</option>
                            {copies.map((c) => (
                              <option key={c.id} value={c.id}>
                                Дозаполнить «{c.name}» · миграция №
                                {c.migration_id} · {c.target_id}
                              </option>
                            ))}
                          </select>
                        </label>
                      )}
                    </>
                  )}
                </div>
              )}
              {playlists.length ? (
                <>
                  <fieldset className="mode">
                    <legend>Плейлисты</legend>
                    <label>
                      <input
                        type="radio"
                        name="playlist-mode"
                        checked={!allPlaylists}
                        onChange={() => setAll(false)}
                      />
                      Выбрать вручную
                    </label>
                    <label>
                      <input
                        type="radio"
                        name="playlist-mode"
                        checked={allPlaylists}
                        onChange={() => setAll(true)}
                      />
                      Все плейлисты
                    </label>
                  </fieldset>
                  <div className="playlist-list">
                    {playlists.map((playlist) => (
                      <label
                        className="choice playlist-option"
                        key={playlist.id}
                      >
                        <input
                          type="checkbox"
                          disabled={allPlaylists}
                          checked={
                            allPlaylists || selectedIds.includes(playlist.id)
                          }
                          onChange={(event) =>
                            setSelectedIds((ids) =>
                              event.target.checked
                                ? [...ids, playlist.id]
                                : ids.filter((id) => id !== playlist.id),
                            )
                          }
                        />
                        <ListMusic size={17} aria-hidden />
                        <span>{playlist.title}</span>
                        {playlist.track_count != null && (
                          <small aria-label={`Треков: ${playlist.track_count}`}>
                            {playlist.track_count}
                          </small>
                        )}
                      </label>
                    ))}
                  </div>
                </>
              ) : (
                <p className="muted small">
                  Пользовательских плейлистов пока нет.
                </p>
              )}
            </fieldset>
          )}
        </Card>
      </div>
      <Card className="form-card selection-preview">
        <h2>Перед запуском</h2>
        {moveLikes && (
          <div className="planned">
            <Heart size={18} aria-hidden />
            <div>
              <strong>{likes?.title}</strong>
              <p className="muted small">
                В Liked Songs
                {likeCopy
                  ? reuse
                    ? " и выбранную копию"
                    : " и приватный плейлист"
                  : ""}
                {restore && " · С восстановлением снятых лайков"}
              </p>
            </div>
          </div>
        )}
        {selected.length > 0 && (
          <div className="planned">
            <ListMusic size={18} aria-hidden />
            <div>
              <strong>Плейлистов: {selected.length}</strong>
              <p className="muted small">Новые приватные плейлисты Spotify</p>
              <ul>
                {selected.map((item) => (
                  <li key={item.id}>
                    {item.title}
                    {item.track_count != null && (
                      <small> · {item.track_count}</small>
                    )}
                  </li>
                ))}
              </ul>
            </div>
          </div>
        )}
        {!hasSelection && (
          <p className="muted">
            Выбери лайки или плейлисты, чтобы увидеть состав переноса.
          </p>
        )}
        <label className="choice">
          <input
            type="checkbox"
            checked={deferExtended}
            disabled={busy || Boolean(draftId)}
            onChange={(event) => setDeferExtended(event.target.checked)}
          />
          <span>Сделать паузу перед расширенным поиском</span>
        </label>
        <p className="muted small">
          Сначала проверим каждый уникальный трек одним запросом. Во втором
          проходе попробуем другие варианты для нерешённых треков.
        </p>
        <label className="choice">
          <input
            type="checkbox"
            checked={autoResume}
            disabled={busy || Boolean(draftId)}
            onChange={(event) => setAutoResume(event.target.checked)}
          />
          <span>Автоматически продолжать после исчерпания квоты Spotify</span>
        </label>
        <p className="muted small">
          Если Spotify укажет время ожидания, приложение один раз повторит
          прерванную операцию.
        </p>
        {draftId && failure && (
          <p className="muted small">Черновик №{draftId} сохранён.</p>
        )}
        {failure && <Notice message={failure} />}
        <Button
          type="submit"
          disabled={busy || cacheBusy || (!hasSelection && !draftId)}
        >
          {busy
            ? "Запускаем…"
            : draftId
              ? "Повторить запуск"
              : "Запустить поиск"}
          <ArrowRight aria-hidden />
        </Button>
        <p className="footnote">
          <LockKeyhole size={15} aria-hidden /> Поиск читает каталоги. Запись в
          Spotify требует отдельного подтверждения.
        </p>
      </Card>
    </form>
  );
}

function LinkIllustration() {
  return (
    <span className="empty-icon">
      <Plus size={24} aria-hidden />
    </span>
  );
}

function HistoryCache({
  source,
  target,
  market,
  disabled,
  setBusy,
}: {
  source: number;
  target: number;
  market: string;
  disabled: boolean;
  setBusy: (value: boolean) => void;
}) {
  const [preview, setPreview] = useState<CachePreview | null>(null);
  const [message, setMessage] = useState("");
  async function run(token?: string) {
    setBusy(true);
    setMessage("");
    setPreview(null);
    try {
      const result = await api.cacheHistory(source, target, market, token);
      if (token)
        setMessage(
          `Сохранено совпадений — ${result.eligible}. Конфликтов для проверки — ${result.conflicts}.`,
        );
      else setPreview(result);
    } catch (error) {
      setMessage(asMessage(error));
    } finally {
      setBusy(false);
    }
  }
  return (
    <details>
      <summary>Заполнить кеш из истории</summary>
      <div className="stack">
        <p className="small muted">
          Проверим решения за последние 30 дней для выбранных аккаунтов и
          страны. Конфликтующие варианты потребуют ручного выбора в новой
          миграции.
        </p>
        <Button
          type="button"
          variant="outline"
          disabled={disabled}
          onClick={() => void run()}
        >
          Проверить историю
        </Button>
        {preview && (
          <>
            <p role="status">
              Пригодных совпадений — {preview.eligible}. Конфликтов —{" "}
              {preview.conflicts}.
            </p>
            {preview.eligible + preview.conflicts > 0 && (
              <Button
                type="button"
                disabled={disabled}
                onClick={() => void run(preview.token)}
              >
                Сохранить в кеш
              </Button>
            )}
          </>
        )}
        {message && <p role="status">{message}</p>}
      </div>
    </details>
  );
}
