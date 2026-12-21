import { ChevronLeft, ChevronRight } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { Notice } from "./accounts";
import { asMessage, errorMessage } from "./api";
import { Button } from "./components/ui/button";
import { Dialog } from "./components/ui/dialog";
import { MatchReviewDialog } from "./match-review-dialog";
import {
  reviewApi,
  type OrderPage,
  type OrderPlaylist,
  type OrderView,
  type OrderFilter,
} from "./review-api";
import { matchLabels, spotifyHref } from "./review-ui";

const size = 50;
const reasons: Record<string, string> = {
  REVIEW_REQUIRED: "Нужно выбрать запись",
  NOT_FOUND: "Совпадение не найдено",
  UNAVAILABLE: "Трек недоступен",
  SKIPPED: "Пропущено вручную",
  DUPLICATE_LIKE: "Уже учтено в Liked Songs",
  PENDING: "Поиск не завершён",
};

function explanation(row: OrderPage["items"][number]) {
  if (row.match?.pending_spotify_id) return "Ссылка ожидает проверки";
  if (row.error === "target_track_missing") return "Нет ID трека Spotify";
  if (row.error) return errorMessage(row.error);
  return reasons[row.decision] ?? matchLabels[row.decision] ?? row.decision;
}

export function TrackOrderDialog({
  id,
  initial,
  playlists,
  copy,
  setCopy,
  editable,
  waitMessage,
  onChanged,
  onClose,
  onPreview,
}: {
  id: number;
  initial: number;
  playlists: OrderPlaylist[];
  copy: boolean;
  setCopy?: (copy: boolean) => void;
  editable: boolean;
  waitMessage: string;
  onChanged: () => void;
  onClose: () => void;
  onPreview?: () => void;
}) {
  const [playlistId, setPlaylistId] = useState(initial);
  const playlist = playlists.find((p) => p.id === playlistId);
  const [view, setView] = useState<OrderView>("compare");
  const [filter, setFilter] = useState<OrderFilter>("all");
  const [offset, setOffset] = useState(0);
  const [jump, setJump] = useState("");
  const [focus, setFocus] = useState<number>();
  const [data, setData] = useState<OrderPage>();
  const [failure, setFailure] = useState("");
  const [attempt, setAttempt] = useState(0);
  const [editing, setEditing] = useState<number>();
  const [changed, setChanged] = useState<number>();
  const list = useRef<HTMLDivElement>(null);
  const unordered = playlist?.likes && !copy;
  const compact = view === "spotify";
  useEffect(() => {
    const controller = new AbortController();
    setFailure("");
    setData(undefined);
    reviewApi
      .order(
        id,
        {
          playlist_id: playlistId,
          order_view: view,
          order_filter: filter,
          copy_likes_to_playlist: copy,
          offset,
          limit: size,
          changed_track_id: changed,
        },
        controller.signal,
      )
      .then(
        (result) => {
          if (controller.signal.aborted) return;
          if (offset > 0 && offset >= result.total) {
            setOffset(
              Math.max(0, Math.floor((result.total - 1) / size) * size),
            );
            return;
          }
          setData(result);
        },
        (error) => {
          if (!controller.signal.aborted) setFailure(asMessage(error));
        },
      );
    return () => controller.abort();
  }, [id, playlistId, view, copy, filter, offset, changed, attempt]);

  useEffect(() => {
    if (!data || !list.current) return;
    const hit = list.current.querySelector<HTMLElement>("[data-jump]");
    list.current.scrollTop = hit ? hit.offsetTop - 48 : 0;
  }, [data, focus]);

  function move(to = 0) {
    setOffset(to);
    setFocus(undefined);
    setJump("");
  }
  function reset() {
    move();
    setFilter("all");
    setView("compare");
  }
  const maximum = compact ? data?.destination_total : data?.source_total;
  const jumpLabel = compact ? "Номер в Spotify" : "Исходный номер";
  return (
    <>
      <Dialog title="Порядок треков" busy={false} onClose={onClose}>
        <div className="review-filters order-filters">
          <div>
            <label htmlFor="order-playlist">Плейлист</label>
            <select
              id="order-playlist"
              value={playlistId}
              onChange={(event) => {
                setPlaylistId(Number(event.target.value));
                reset();
              }}
            >
              {playlists.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.name}
                </option>
              ))}
            </select>
          </div>
          <div>
            <label htmlFor="order-filter">Показать</label>
            <select
              id="order-filter"
              value={filter}
              onChange={(event) => {
                setFilter(event.target.value as OrderFilter);
                move();
              }}
            >
              <option value="all">Все позиции</option>
              {!compact && <option value="gaps">Только пропуски</option>}
              {!compact && <option value="ready">Только готовые</option>}
              <option value="repeats">Повторы оригинала</option>
            </select>
          </div>
          <form
            onSubmit={(event) => {
              event.preventDefault();
              const n = Number(jump) - 1;
              if (!maximum || !Number.isInteger(n) || n < 0 || n >= maximum)
                return;
              setFilter("all");
              setOffset(Math.floor(n / size) * size);
              setFocus(n);
            }}
          >
            <label htmlFor="order-number">{jumpLabel}</label>
            <div className="review-inline">
              <input
                id="order-number"
                type="number"
                placeholder="№"
                min={1}
                max={maximum}
                value={jump}
                onChange={(event) => setJump(event.target.value)}
                required
              />
              <Button variant="outline" type="submit" disabled={!maximum}>
                Перейти
              </Button>
            </div>
          </form>
        </div>
        {playlist?.likes && (
          <div className="order-likes">
            <p className="muted small">
              Spotify управляет порядком в Liked Songs. Одинаковые записи
              добавляются один раз. Чтобы сохранить исходный порядок и повторы,
              выбери приватную копию.
            </p>
            <label className="choice">
              <input
                type="checkbox"
                disabled={!setCopy}
                checked={copy}
                onChange={(e) => {
                  setCopy?.(e.target.checked);
                  reset();
                }}
              />
              Создать приватную копию лайков
            </label>
          </div>
        )}
        <div className="review-bulk">
          <Button
            size="sm"
            aria-pressed={!compact}
            variant={compact ? "outline" : "default"}
            onClick={reset}
          >
            Сравнение
          </Button>
          <Button
            size="sm"
            aria-pressed={compact}
            variant={compact ? "default" : "outline"}
            disabled={unordered}
            onClick={() => {
              move();
              setFilter("all");
              setView("spotify");
            }}
          >
            Как будет в Spotify
          </Button>
        </div>
        {failure ? (
          <>
            <Notice message={failure} />
            <Button variant="outline" onClick={() => setAttempt((a) => a + 1)}>
              Загрузить ещё раз
            </Button>
          </>
        ) : !data ? (
          <p role="status">Рассчитываем порядок…</p>
        ) : (
          <>
            <p className="small muted">
              В источнике · {data.source_total}{" "}
              {data.liked_total !== null && (
                <> · Liked Songs · {data.liked_total}</>
              )}{" "}
              {data.ordered && <> · В плейлисте · {data.destination_total}</>} ·
              Пропуски · {data.source_total - data.destination_total}
            </p>
            {data.affected?.length ? (
              <div role="status" className="order-affected small">
                Одно решение действует на все вхождения.{" "}
                {data.affected.map((g) => (
                  <p key={g.playlist_id}>
                    {g.name} · {g.count} поз. · №{" "}
                    {g.positions.map((n) => n + 1).join(", ")}
                    {g.count > g.positions.length ? "…" : ""}
                  </p>
                ))}
              </div>
            ) : null}
            {!data.items.length ? (
              <p className="muted">
                {data.source_total === 0
                  ? "Плейлист пуст."
                  : compact && data.destination_total === 0
                    ? "Готовых треков пока нет."
                    : "По этому фильтру позиций нет."}
              </p>
            ) : (
              <div
                ref={list}
                className="review-table-wrap order-scroll"
                role="region"
                aria-label="Позиции плейлиста"
                tabIndex={0}
              >
                <table className="review-table order-table">
                  <thead>
                    <tr>
                      {!compact && (
                        <>
                          <th>№</th>
                          <th>Яндекс Музыка</th>
                        </>
                      )}
                      {data.ordered && <th>№ Spotify</th>}
                      <th>Spotify</th>
                      <th>Состояние</th>
                      <th>Решение</th>
                    </tr>
                  </thead>
                  <tbody>
                    {data.items.map((row) => {
                      const match = row.match;
                      const ready = row.decision === "READY";
                      const selected = match?.candidates.find(
                        (c) => c.id === match.target_track_id,
                      );
                      const href = selected && spotifyHref(selected);
                      const label = selected?.name ?? match?.target_track_id;
                      const number = compact
                        ? row.target_position
                        : row.position;
                      return (
                        <tr
                          key={row.position}
                          data-jump={number === focus ? true : undefined}
                          className={
                            row.track?.id === changed && changed !== undefined
                              ? "is-affected"
                              : undefined
                          }
                        >
                          {!compact && (
                            <>
                              <td data-label="Яндекс Музыка">
                                {row.position + 1}
                              </td>
                              <td>
                                <strong>
                                  {row.track?.title || "Нет данных"}
                                </strong>
                                <span className="small muted">
                                  {row.track?.artists.join(", ")}
                                </span>
                              </td>
                            </>
                          )}
                          {data.ordered && (
                            <td data-label="Spotify">
                              {row.target_position === null
                                ? "—"
                                : row.target_position + 1}
                            </td>
                          )}
                          <td>
                            {!data.ordered && (
                              <span className="order-mobile-label">
                                Spotify
                              </span>
                            )}
                            {label ? (
                              <>
                                {href ? (
                                  <a
                                    className="review-link"
                                    href={href}
                                    target="_blank"
                                    rel="noreferrer"
                                  >
                                    {label}
                                  </a>
                                ) : (
                                  label
                                )}
                                <span className="small muted">
                                  {selected?.artists?.join(", ")}
                                </span>
                              </>
                            ) : (
                              "—"
                            )}
                          </td>
                          <td className="order-state">
                            <span className={ready ? "order-ready" : "muted"}>
                              {ready
                                ? match?.manually_selected
                                  ? "Выбрано вручную"
                                  : "Готово"
                                : explanation(row)}
                            </span>
                            {row.occurrences > 1 && (
                              <span className="small muted">
                                Вхождений · {row.occurrences}
                              </span>
                            )}
                          </td>
                          <td className="order-action">
                            {match && (
                              <Button
                                size="sm"
                                variant="outline"
                                aria-label={`Проверить позицию ${row.position + 1}`}
                                onClick={() => setEditing(match.id)}
                              >
                                {editable
                                  ? ready
                                    ? "Изменить"
                                    : "Проверить"
                                  : "Открыть"}
                              </Button>
                            )}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}
            <div className="review-bulk order-footer">
              {onPreview && (
                <Button onClick={onPreview}>К сводке импорта</Button>
              )}
              {data.total > 0 && (
                <div className="review-pagination">
                  <span className="small">
                    {offset + 1}–{offset + data.items.length} из {data.total}
                  </span>
                  <Button
                    variant="outline"
                    size="icon-sm"
                    aria-label="Предыдущие позиции"
                    disabled={!offset}
                    onClick={() => move(offset - size)}
                  >
                    <ChevronLeft aria-hidden />
                  </Button>
                  <Button
                    variant="outline"
                    size="icon-sm"
                    aria-label="Следующие позиции"
                    disabled={offset + size >= data.total}
                    onClick={() => move(offset + size)}
                  >
                    <ChevronRight aria-hidden />
                  </Button>
                </div>
              )}
            </div>
          </>
        )}
      </Dialog>
      {editing !== undefined && (
        <MatchReviewDialog
          migrationId={id}
          initialMatchId={editing}
          editable={editable}
          waitMessage={waitMessage}
          onClose={() => setEditing(undefined)}
          onChanged={(trackId) => {
            setChanged(trackId);
            setAttempt((a) => a + 1);
            onChanged();
          }}
        />
      )}
    </>
  );
}
