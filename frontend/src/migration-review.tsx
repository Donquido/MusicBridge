import { ExplicitReview } from "./explicit-review";
import { ArrowLeft, ChevronLeft, ChevronRight, Search } from "lucide-react";
import { useEffect, useState, type FormEvent } from "react";
import { Notice } from "./accounts";
import { ApiRequestError, asMessage } from "./api";
import { Button } from "./components/ui/button";
import { Card } from "./components/ui/card";
import { ImportPreviewDialog } from "./import-preview-dialog";
import { TrackOrderDialog } from "./track-order-dialog";
import { MatchReviewDialog } from "./match-review-dialog";
import { migrationHref } from "./migration-status";
import {
  reviewApi,
  type LikeGroup,
  type MatchFilter,
  type MatchOrder,
  type MatchPage,
} from "./review-api";
import {
  matchLabels,
  scoreLabel,
  sourceHref,
  SpotifyBrand,
  spotifyHref,
} from "./review-ui";

const pageSize = 25;
const filters: MatchFilter[] = [
  "attention",
  "all",
  "REVIEW_REQUIRED",
  "MATCHED",
  "NOT_FOUND",
  "UNAVAILABLE",
  "ERROR",
  "SKIPPED",
  "PENDING",
];

export function MigrationReview({
  id,
  revision,
}: {
  id: number;
  revision: number;
}) {
  const [page, setPage] = useState<MatchPage | null>(null);
  const [input, setInput] = useState("");
  const [query, setQuery] = useState("");
  const [group, setGroup] = useState<LikeGroup>();
  const [status, setStatus] = useState<MatchFilter>("attention");
  const [sort, setSort] = useState<MatchOrder>("source");
  const [offset, setOffset] = useState(0);
  const [selected, setSelected] = useState<number[]>([]);
  const [loading, setLoading] = useState(true);
  const [attempt, setAttempt] = useState(0);
  const [failure, setFailure] = useState("");
  const [bulkError, setBulkError] = useState("");
  const [bulkFeedback, setBulkFeedback] = useState("");
  const [bulkPending, setBulkPending] = useState(false);
  const [copy, setCopy] = useState<boolean>();
  const [order, setOrder] = useState<number>();
  const [opened, setOpened] = useState<number | "preview" | "staged" | null>(
    null,
  );

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setFailure("");
    reviewApi
      .tracks(
        id,
        {
          status,
          sort,
          q: query,
          limit: pageSize,
          offset,
          ...(group ? { like_group: group } : {}),
        },
        controller.signal,
      )
      .then(
        (result) => {
          if (controller.signal.aborted) return;
          if (offset > 0 && offset >= result.total) {
            setOffset(
              Math.max(0, Math.ceil(result.total / pageSize) - 1) * pageSize,
            );
            setSelected([]);
            return;
          }
          setPage(result);
          setLoading(false);
        },
        (error: unknown) => {
          if (controller.signal.aborted) return;
          setFailure(asMessage(error));
          setLoading(false);
        },
      );
    return () => controller.abort();
  }, [id, status, sort, offset, query, revision, attempt, group]);

  const offline = Boolean(page?.local_review);
  const online = page?.migration_status === "AWAITING_REVIEW";
  const editable = online || offline;
  const completed = page?.migration_status === "COMPLETED";
  const waitMessage = offline
    ? (page?.migration_status === "PAUSED"
        ? "Поиск на паузе."
        : "Квота Spotify исчерпана.") +
      (page?.resume_at
        ? " Повтор возможен с " +
          new Date(page.resume_at).toLocaleString("ru-RU") +
          "."
        : " Поиск доступен после возобновления задачи.")
    : "";
  const ids =
    page?.items.flatMap((item) => (item.match ? [item.match.id] : [])) ?? [];
  const selectedIds = ids.filter((matchId) => selected.includes(matchId));
  const locked = loading || bulkPending || Boolean(failure);
  const allSelected = ids.length > 0 && ids.length === selectedIds.length;

  function openPage(nextOffset: number) {
    setOffset(nextOffset);
    setSelected([]);
    setBulkFeedback("");
    setBulkError("");
  }

  function search(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setQuery(input.trim());
    openPage(0);
  }

  function reload() {
    setAttempt((value) => value + 1);
  }

  async function bulk(action: "skip" | "search") {
    if (locked || !editable || !selectedIds.length) return;
    setBulkPending(true);
    setBulkFeedback("");
    setBulkError("");
    try {
      const versions = Object.fromEntries(
        page?.items.flatMap(({ match }) =>
          match && selectedIds.includes(match.id) && match.version !== undefined
            ? [[match.id, match.version]]
            : [],
        ) ?? [],
      );
      const result = await reviewApi.bulk(
        id,
        action,
        selectedIds,
        Object.keys(versions).length ? versions : undefined,
      );
      setSelected([]);
      setBulkFeedback(
        action === "skip"
          ? `Пропущено: ${result.updated_match_ids.length}.`
          : `Поиск завершён: ${result.updated_match_ids.length}.`,
      );
    } catch (error) {
      if (error instanceof ApiRequestError && error.updatedMatchIds?.length) {
        const updated = error.updatedMatchIds;
        setSelected((current) =>
          current.filter((value) => !updated.includes(value)),
        );
        setBulkFeedback(
          `Поиск завершён: ${updated.length} из ${selectedIds.length}.`,
        );
      }
      setBulkError(asMessage(error));
    } finally {
      setBulkPending(false);
      reload();
    }
  }

  return (
    <div className="subpage review-page">
      <a className="progress-back small" href={migrationHref(id)}>
        <ArrowLeft size={17} aria-hidden />К прогрессу
      </a>
      <div className="review-page-heading">
        <h1>Проверка совпадений</h1>
        {(editable || completed) && page?.order_playlists?.length ? (
          <Button
            variant="outline"
            disabled={locked}
            onClick={() => setOrder(page.order_playlists?.[0]?.id)}
          >
            Порядок треков
          </Button>
        ) : null}
        {page?.staged_enabled &&
          (editable || page.migration_status === "WAITING_RATE_LIMIT") && (
            <Button
              variant="outline"
              disabled={locked}
              onClick={() => setOpened("staged")}
            >
              Перенести готовые сейчас
            </Button>
          )}
        {online && !page?.staged_started && (
          <Button disabled={locked} onClick={() => setOpened("preview")}>
            Предпросмотр импорта
          </Button>
        )}
      </div>
      {offline && (
        <p role="status">
          {waitMessage} Можно выбрать сохранённого кандидата без запросов к
          Spotify. Отложенный трек останется в очереди, пропущенный не попадёт в
          импорт.
        </p>
      )}
      {page && !editable && (
        <p className="muted">Решения доступны для просмотра.</p>
      )}
      {page?.like_summary && (
        <section aria-label="Сравнение лайков">
          <h2>Лайки Яндекса</h2>
          <p className="muted small">
            {page.like_summary.previous_id
              ? "Последний завершённый перенос №" +
                page.like_summary.previous_id
              : "Первый перенос для этой пары аккаунтов"}
          </p>
          <div className="review-bulk">
            {(["new", "unresolved", "transferred"] as const).map((key) => (
              <Button
                key={key}
                size="sm"
                disabled={locked}
                aria-pressed={group === key}
                variant={group === key ? "default" : "outline"}
                onClick={() => {
                  setGroup(group === key ? undefined : key);
                  setStatus("all");
                  setInput("");
                  setQuery("");
                  openPage(0);
                }}
              >
                {
                  {
                    new: "Новые",
                    unresolved: "Ранее не перенесены",
                    transferred: "Уже перенесены",
                  }[key]
                }{" "}
                · {page.like_summary![key]}
              </Button>
            ))}
            {group && (
              <Button
                size="sm"
                variant="outline"
                onClick={() => {
                  setGroup(undefined);
                  openPage(0);
                }}
              >
                Все коллекции
              </Button>
            )}
          </div>
        </section>
      )}
      {editable && !page?.staged_started && (
        <ExplicitReview
          key={id}
          id={id}
          changed={() => {
            openPage(0);
            reload();
          }}
        />
      )}
      <Card className="form-card review-list">
        <div className="review-filters">
          <form onSubmit={search}>
            <label htmlFor="match-query">Название или исполнитель</label>
            <div className="review-inline">
              <input
                id="match-query"
                type="search"
                value={input}
                maxLength={250}
                onChange={(event) => setInput(event.target.value)}
              />
              <Button
                size="sm"
                variant="outline"
                type="submit"
                disabled={bulkPending}
              >
                <Search aria-hidden />
                Найти
              </Button>
            </div>
          </form>
          <div>
            <label htmlFor="match-status">Статус</label>
            <select
              id="match-status"
              disabled={bulkPending}
              value={status}
              onChange={(event) => {
                setStatus(event.target.value as MatchFilter);
                openPage(0);
              }}
            >
              {filters.map((filter) => (
                <option key={filter} value={filter}>
                  {filter === "attention"
                    ? "Требуют внимания"
                    : filter === "all"
                      ? "Все треки"
                      : matchLabels[filter]}
                </option>
              ))}
            </select>
          </div>
          <div>
            <label htmlFor="match-sort">Сортировка</label>
            <select
              id="match-sort"
              disabled={bulkPending}
              value={sort}
              onChange={(event) => {
                setSort(event.target.value as MatchOrder);
                openPage(0);
              }}
            >
              <option value="source">Порядок источника</option>
              <option value="score_desc">Сначала высокая оценка</option>
              <option value="score_asc">Сначала низкая оценка</option>
            </select>
          </div>
        </div>
        {editable && (
          <div className="review-bulk">
            <span className="small muted">Выбрано: {selectedIds.length}</span>
            <Button
              size="sm"
              variant="outline"
              disabled={locked || !selectedIds.length}
              onClick={() => void bulk("skip")}
            >
              Пропустить выбранные
            </Button>
            <Button
              size="sm"
              variant="outline"
              disabled={offline || locked || !selectedIds.length}
              onClick={() => void bulk("search")}
            >
              Повторить поиск выбранных
            </Button>
          </div>
        )}
        {bulkPending && (
          <p role="status" className="muted small">
            Обрабатываем выбранные треки…
          </p>
        )}
        {bulkFeedback && (
          <p role="status" className="small">
            {bulkFeedback}
          </p>
        )}
        {bulkError && <Notice message={bulkError} />}
        {loading && (
          <p role="status" className="muted small">
            Загружаем совпадения…
          </p>
        )}
        {failure && <Notice message={failure} />}
        {!loading && !failure && !page?.items.length && (
          <p className="muted">
            {status === "attention" && !query
              ? "Треков, требующих внимания, нет."
              : "Треки по этому запросу не найдены."}
          </p>
        )}
        {page && page.items.length > 0 && (
          <>
            <div
              className="review-table-wrap"
              role="region"
              aria-label="Таблица совпадений"
              tabIndex={0}
            >
              <table
                className="review-table"
                aria-label="Совпадения"
                aria-busy={loading}
              >
                <thead>
                  <tr>
                    {editable && (
                      <th scope="col">
                        <input
                          type="checkbox"
                          aria-label="Выбрать все на странице"
                          disabled={locked || !ids.length}
                          checked={allSelected}
                          onChange={(event) =>
                            setSelected(event.target.checked ? ids : [])
                          }
                        />
                      </th>
                    )}
                    <th scope="col">Оригинал</th>
                    <th scope="col">
                      <span className="review-spotify-column">
                        Найденная композиция <SpotifyBrand />
                      </span>
                    </th>
                    <th scope="col">Оценка</th>
                    <th scope="col">Статус</th>
                    <th scope="col">Действия</th>
                  </tr>
                </thead>
                <tbody>
                  {page.items.map(({ track, match }) => {
                    const title = track.title || "Без названия";
                    const matchId = match?.id;
                    const candidate = match?.target_track_id
                      ? match.candidates.find(
                          (item) => item.id === match.target_track_id,
                        )
                      : match?.candidates[0];
                    const matchedHref = candidate && spotifyHref(candidate);
                    const originalHref = sourceHref(track);
                    const actionLabel = !editable
                      ? "Посмотреть"
                      : match?.status === "MATCHED"
                        ? "Изменить"
                        : !offline && match?.status === "NOT_FOUND"
                          ? "Найти"
                          : "Проверить";
                    return (
                      <tr key={track.id}>
                        {editable && (
                          <td>
                            {matchId && (
                              <input
                                type="checkbox"
                                aria-label={`Выбрать ${title}`}
                                checked={selectedIds.includes(matchId)}
                                disabled={locked}
                                onChange={(event) =>
                                  setSelected(
                                    event.target.checked
                                      ? [...selectedIds, matchId]
                                      : selectedIds.filter(
                                          (value) => value !== matchId,
                                        ),
                                  )
                                }
                              />
                            )}
                          </td>
                        )}
                        <td>
                          {originalHref ? (
                            <a
                              className="review-link"
                              href={originalHref}
                              target="_blank"
                              rel="noreferrer"
                            >
                              {title}
                            </a>
                          ) : (
                            <strong>{title}</strong>
                          )}
                          {track.artists.length > 0 && (
                            <span className="muted small">
                              {track.artists.join(", ")}
                            </span>
                          )}
                        </td>
                        <td>
                          {candidate ? (
                            <>
                              {matchedHref ? (
                                <a
                                  className="review-link"
                                  href={matchedHref}
                                  target="_blank"
                                  rel="noreferrer"
                                >
                                  {candidate.name}
                                </a>
                              ) : (
                                candidate.name
                              )}
                              {candidate.artists.length > 0 && (
                                <span className="muted small">
                                  {candidate.artists.join(", ")}
                                </span>
                              )}
                              {!match?.target_track_id && (
                                <span className="muted small">Кандидат</span>
                              )}
                            </>
                          ) : (
                            "—"
                          )}
                        </td>
                        <td>
                          {scoreLabel(match?.confidence ?? candidate?.score)}
                        </td>
                        <td>
                          {match?.pending_spotify_id
                            ? "Проверка ссылки"
                            : (matchLabels[match?.status ?? "PENDING"] ??
                              match?.status)}
                        </td>
                        <td>
                          {matchId && (
                            <Button
                              size="sm"
                              variant="outline"
                              aria-label={`${actionLabel} ${title}`}
                              disabled={locked}
                              onClick={() => setOpened(matchId)}
                            >
                              {actionLabel}
                            </Button>
                          )}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
            <div className="review-pagination">
              <span className="small muted">
                {page.offset + 1}–
                {Math.min(page.offset + page.limit, page.total)} из {page.total}
              </span>
              <Button
                variant="outline"
                size="icon-sm"
                aria-label="Предыдущая страница"
                disabled={locked || page.offset === 0}
                onClick={() => openPage(Math.max(0, page.offset - page.limit))}
              >
                <ChevronLeft aria-hidden />
              </Button>
              <Button
                variant="outline"
                size="icon-sm"
                aria-label="Следующая страница"
                disabled={locked || page.offset + page.limit >= page.total}
                onClick={() => openPage(page.offset + page.limit)}
              >
                <ChevronRight aria-hidden />
              </Button>
            </div>
          </>
        )}
      </Card>
      {typeof opened === "number" && (
        <MatchReviewDialog
          migrationId={id}
          initialMatchId={opened}
          editable={editable}
          waitMessage={waitMessage}
          onChanged={reload}
          onClose={() => setOpened(null)}
        />
      )}
      {order !== undefined && page?.order_playlists && (
        <TrackOrderDialog
          id={id}
          initial={order}
          playlists={page.order_playlists}
          copy={copy ?? page.copy_likes_to_playlist ?? false}
          setCopy={
            page.staged_started || completed || page.reuse_likes_playlist_id
              ? undefined
              : setCopy
          }
          editable={editable}
          waitMessage={waitMessage}
          onChanged={reload}
          onClose={() => setOrder(undefined)}
          onPreview={
            (online && !page.staged_started) || opened === "staged"
              ? () => {
                  setOrder(undefined);
                  setOpened(opened === "staged" ? "staged" : "preview");
                }
              : undefined
          }
        />
      )}
      {(opened === "preview" || opened === "staged") && order === undefined && (
        <ImportPreviewDialog
          key={String(copy)}
          staged={opened === "staged"}
          copy={copy}
          setCopy={setCopy}
          onOrder={page?.order_playlists?.length ? setOrder : undefined}
          id={id}
          onClose={() => {
            setOpened(null);
            reload();
          }}
        />
      )}
    </div>
  );
}
