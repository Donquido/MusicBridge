import { ArrowRight } from "lucide-react";
import { useEffect, useState } from "react";
import { Notice } from "./accounts";
import { api, asMessage, describeConnection, type Connection } from "./api";
import { Button } from "./components/ui/button";
import { Dialog } from "./components/ui/dialog";
import { migrationHref } from "./migration-status";
import { reviewApi, type ImportPreview } from "./review-api";
import { matchLabels } from "./review-ui";

const blockers: Record<string, string> = {
  no_ready_items: "Новых проверенных треков для переноса пока нет.",
  review_required: "Проверь спорные совпадения или пропусти их.",
  matching_incomplete: "Дождись завершения поиска совпадений.",
  spotify_connection_unavailable: "Подключи аккаунт Spotify заново.",
};
const number = new Intl.NumberFormat("ru-RU");

export function ImportPreviewDialog({
  id,
  staged = false,
  copy,
  setCopy,
  onOrder,
  onClose,
}: {
  id: number;
  staged?: boolean;
  copy?: boolean;
  setCopy: (copy: boolean) => void;
  onOrder?: (playlistId: number) => void;
  onClose: () => void;
}) {
  const [preview, setPreview] = useState<ImportPreview | null>(null);
  const [accounts, setAccounts] = useState<Connection[]>([]);
  const [failure, setFailure] = useState("");
  const [confirmationError, setConfirmationError] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    reviewApi.preview(id, controller.signal, copy, staged).then(
      (result) => {
        if (!controller.signal.aborted) setPreview(result);
      },
      (error: unknown) => {
        if (!controller.signal.aborted) setFailure(asMessage(error));
      },
    );
    return () => controller.abort();
  }, [attempt, id, copy, staged]);

  useEffect(() => {
    const controller = new AbortController();
    api.connections(controller.signal).then(
      (connections) => {
        if (!controller.signal.aborted) setAccounts(connections);
      },
      () => undefined,
    );
    return () => controller.abort();
  }, []);

  const account = accounts.find(
    (item) =>
      item.provider === "spotify" && item.id === preview?.target_connection_id,
  );

  async function confirm() {
    if (!preview?.can_confirm || submitting) return;
    setSubmitting(true);
    setConfirmationError("");
    try {
      setPreview(
        await reviewApi.confirm(id, preview.preview_token, copy, staged),
      );
    } catch (error) {
      setConfirmationError(asMessage(error));
      setPreview(null);
      setFailure("");
      setAttempt((value) => value + 1);
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <Dialog title="Сводка импорта" busy={submitting} onClose={onClose}>
      {confirmationError && <Notice message={confirmationError} />}
      {!preview && !failure && (
        <p role="status" className="muted">
          Загружаем сводку…
        </p>
      )}
      {failure && (
        <>
          <Notice message={failure} />
          <Button
            size="sm"
            variant="outline"
            onClick={() => {
              setFailure("");
              setAttempt((value) => value + 1);
            }}
          >
            Загрузить сводку ещё раз
          </Button>
        </>
      )}
      {preview && (
        <>
          <p>
            <strong>Аккаунт Spotify</strong> ·{" "}
            {account
              ? describeConnection(account)
              : `Подключение №${preview.target_connection_id}`}
          </p>
          {preview.like_summary && (
            <p className="small">
              Новые лайки — {preview.like_summary.new}, ранее не перенесены —{" "}
              {preview.like_summary.unresolved}, уже перенесены —{" "}
              {preview.like_summary.transferred}. Проверим наличие в Spotify.{" "}
              {preview.like_summary.restore
                ? "Восстановим снятые лайки."
                : "Снятые лайки не восстановим."}
            </p>
          )}
          {preview.remaining && (
            <section>
              <h3>Порция №{preview.revision}</h3>
              <p>
                Останется в поиске — {preview.remaining.search}, на проверке —{" "}
                {preview.remaining.review}, в пропусках —{" "}
                {preview.remaining.gaps}.
              </p>
              {preview.remaining.backfill > 0 && (
                <p>
                  В эту порцию входят вставки на исходные места —{" "}
                  {preview.remaining.backfill}. Перед записью проверим порядок в
                  Spotify.
                </p>
              )}
              <p>
                Для следующей порции потребуется новое подтверждение. Spotify
                может ограничить и запись.
              </p>
            </section>
          )}
          <dl className="progress-counters">
            <div>
              <dt>Исходные позиции</dt>
              <dd>{number.format(preview.total_positions)}</dd>
            </div>
            <div>
              <dt>Готовы к импорту</dt>
              <dd>{number.format(preview.ready_positions)}</dd>
            </div>
            <div>
              <dt>Позиции по назначениям</dt>
              <dd>{number.format(preview.destination_items)}</dd>
            </div>
          </dl>
          {Object.keys(preview.excluded).length > 0 && (
            <section
              aria-label="Исключённые позиции"
              className="import-excluded"
            >
              <h3>Исключённые позиции</h3>
              <ul>
                {Object.entries(preview.excluded).map(([reason, count]) => (
                  <li key={reason}>
                    <span>{matchLabels[reason] ?? reason}</span>{" "}
                    <strong>{number.format(count)}</strong>
                  </li>
                ))}
              </ul>
            </section>
          )}
          <section aria-label="Назначения в Spotify">
            <h3>Назначения в Spotify</h3>
            <ul className="import-destinations">
              {preview.collections.map((collection) => (
                <li key={collection.playlist_id}>
                  <strong>{collection.name}</strong>
                  <span className="small muted">
                    {" "}
                    · готовы {number.format(collection.ready_positions)} из{" "}
                    {number.format(collection.total_positions)}
                  </span>
                  <p className="muted small">
                    Пропуски ·{" "}
                    {number.format(
                      collection.total_positions - collection.ready_positions,
                    )}
                  </p>
                  {!preview.confirmed && onOrder && (
                    <Button
                      variant="outline"
                      size="sm"
                      disabled={submitting}
                      onClick={() => onOrder(collection.playlist_id)}
                    >
                      Порядок треков
                    </Button>
                  )}
                  {collection.destinations.some(
                    (d) => d.kind === "liked_songs",
                  ) && (
                    <>
                      <p className="muted small">
                        В Liked Songs порядок задаёт Spotify. Повторы
                        сохраняются только в приватной копии.
                      </p>
                      {!preview.confirmed &&
                        !collection.destinations.some((d) => d.reuse_id) &&
                        (preview.revision ?? 1) === 1 && (
                          <label className="choice">
                            <input
                              type="checkbox"
                              disabled={submitting}
                              checked={collection.destinations.some(
                                (d) => d.kind === "private_playlist",
                              )}
                              onChange={(e) => setCopy(e.target.checked)}
                            />
                            Создать приватную копию лайков в исходном порядке
                          </label>
                        )}
                    </>
                  )}
                  <ul>
                    {collection.destinations.map((destination) => (
                      <li key={destination.kind}>
                        <span>
                          {destination.kind === "private_playlist"
                            ? destination.reuse_id
                              ? `Дозаполнить «${destination.name}» · ${destination.reuse_id}`
                              : `Приватный плейлист «${destination.name}»`
                            : "Liked Songs"}
                        </span>
                        <strong>{number.format(destination.item_count)}</strong>
                      </li>
                    ))}
                  </ul>
                </li>
              ))}
            </ul>
          </section>
          {preview.blockers.length > 0 && (
            <ul className="review-blockers">
              {preview.blockers.map((code) => (
                <li key={code}>
                  {blockers[code] ?? "План импорта пока недоступен."}
                </li>
              ))}
            </ul>
          )}
          {preview.confirmed ? (
            <div className="review-dialog-actions">
              <p role="status">Импорт подтверждён.</p>
              <Button asChild>
                <a href={migrationHref(id)}>
                  К прогрессу
                  <ArrowRight aria-hidden />
                </a>
              </Button>
            </div>
          ) : (
            <>
              <p className="muted small">
                {staged && preview.can_confirm && !preview.destination_items
                  ? "Все решения приняты. Можно завершить миграцию без новых записей."
                  : "Подтверждение запускает запись в указанную медиатеку Spotify."}
              </p>
              <div className="review-dialog-actions">
                <Button
                  variant="outline"
                  disabled={submitting}
                  onClick={onClose}
                >
                  Назад к проверке
                </Button>
                <Button
                  disabled={!preview.can_confirm || submitting}
                  onClick={() => void confirm()}
                >
                  {submitting
                    ? "Подтверждаем…"
                    : staged && preview.can_confirm
                      ? preview.destination_items
                        ? "Подтвердить порцию"
                        : "Завершить миграцию"
                      : "Подтвердить импорт в Spotify"}
                </Button>
              </div>
            </>
          )}
        </>
      )}
    </Dialog>
  );
}
