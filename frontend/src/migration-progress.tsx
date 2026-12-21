import { ArrowLeft, Clock3, Music2 } from "lucide-react";
import { useEffect, useState } from "react";
import { Notice } from "./accounts";
import {
  api,
  ApiRequestError,
  asMessage,
  errorMessage,
  type MigrationAction,
  type MigrationProgress,
  type SpotifyUsage,
} from "./api";
import { Button } from "./components/ui/button";
import { Card } from "./components/ui/card";
import {
  hasMigrationReport,
  MigrationStatus,
  reportHref,
  reviewHref,
} from "./migration-status";

const running = new Set(["FETCHING", "MATCHING", "IMPORTING"]);
const waiting = new Set(["WAITING_RATE_LIMIT", "WAITING_QUOTA"]);
const active = new Set([
  ...running,
  ...waiting,
  "PAUSED",
  "WAITING_PLAYLIST_RESOLUTION",
]);
const cancellable = new Set([
  ...active,
  "CREATED",
  "FAILED",
  "AWAITING_REVIEW",
  "READY",
]);
const phases: Record<string, { label: string; unit: string }> = {
  FETCHING: {
    label: "Чтение коллекций Яндекс Музыки",
    unit: "Позиции в коллекциях",
  },
  MATCHING: { label: "Поиск совпадений в Spotify", unit: "Уникальные треки" },
  IMPORTING: { label: "Импорт в Spotify", unit: "Позиции по назначениям" },
};
const messages: Record<string, string> = {
  WAITING_RATE_LIMIT: "Spotify ограничил частоту запросов.",

  WAITING_PLAYLIST_RESOLUTION:
    "Spotify не подтвердил создание плейлиста. Требуется ручное разрешение.",
};
const number = new Intl.NumberFormat("ru-RU");
const dateTime = new Intl.DateTimeFormat("ru-RU", {
  dateStyle: "medium",
  timeStyle: "medium",
});

function Counters({ values }: { values: [string, number][] }) {
  return (
    <dl className="progress-counters">
      {values.map(([label, count]) => (
        <div key={label}>
          <dt className="muted">{label}</dt>
          <dd>{number.format(count)}</dd>
        </div>
      ))}
    </dl>
  );
}

export function ProgressScreen({
  id,
  revision,
}: {
  id: number;
  revision: number;
}) {
  const [progress, setProgress] = useState<MigrationProgress | null>(null);
  const [readError, setReadError] = useState("");
  const [actionError, setActionError] = useState("");
  const [action, setAction] = useState<
    MigrationAction | "quota" | "two-pass" | null
  >(null);
  const [confirmCancel, setConfirmCancel] = useState(false);

  useEffect(() => {
    if (action) return;
    const controller = new AbortController();
    let timer: number | undefined;
    let inFlight = false;
    let poll = true;

    async function read() {
      if (inFlight) return;
      inFlight = true;
      window.clearTimeout(timer);
      try {
        const signal = AbortSignal.any([
          controller.signal,
          AbortSignal.timeout(10_000),
        ]);
        const snapshot = await api.progress(id, signal);
        if (controller.signal.aborted) return;
        poll = active.has(snapshot.status);
        setProgress(snapshot);
        setReadError("");
      } catch (error) {
        if (controller.signal.aborted) return;
        if (error instanceof ApiRequestError && error.status === 404) {
          poll = false;
          setProgress(null);
        }
        setReadError(
          error instanceof DOMException && error.name === "TimeoutError"
            ? "Backend долго отвечает. Попробуй обновить прогресс."
            : asMessage(error),
        );
      } finally {
        inFlight = false;
        if (poll && !controller.signal.aborted && !document.hidden) {
          timer = window.setTimeout(read, 2000);
        }
      }
    }

    function onVisibilityChange() {
      if (document.hidden) window.clearTimeout(timer);
      else void read();
    }

    function onPageShow(event: PageTransitionEvent) {
      if (event.persisted) void read();
    }

    void read();
    document.addEventListener("visibilitychange", onVisibilityChange);
    window.addEventListener("pageshow", onPageShow);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", onVisibilityChange);
      window.removeEventListener("pageshow", onPageShow);
    };
  }, [action, id, revision]);

  async function send(command: MigrationAction | "quota" | "two-pass") {
    if (action) return;
    setActionError("");
    setConfirmCancel(false);
    setAction(command);
    try {
      if (command === "two-pass") {
        await api.enableTwoPass(id);
        return;
      }
      if (command === "quota") {
        const updated = await api.setQuotaAutoResume(
          id,
          !progress?.quota_auto_resume,
        );
        setProgress((current) => current && { ...current, ...updated });
        return;
      }
      const updated = await api.migrationAction(id, command);
      setProgress(
        (current) =>
          current && {
            ...current,
            status: updated.status,
            resume_at: updated.resume_at,
            error: updated.error,
          },
      );
    } catch (error) {
      setActionError(asMessage(error));
    } finally {
      setAction(null);
    }
  }

  return (
    <div className="subpage progress-page">
      <a className="progress-back small" href="#overview">
        <ArrowLeft size={17} aria-hidden />К обзору
      </a>
      <h1>Миграция №{id}</h1>
      {readError && <Notice message={readError} />}
      {!progress && !readError && (
        <p role="status" className="muted">
          Загружаем прогресс…
        </p>
      )}
      {progress && (
        <>
          {progress.status === "COMPLETED" && (
            <div className="progress-actions">
              <Button asChild variant="outline">
                <a href={reviewHref(id)}>Порядок треков</a>
              </Button>
            </div>
          )}
          {(progress.status === "AWAITING_REVIEW" ||
            (progress.phase === "MATCHING" &&
              (["PAUSED", "WAITING_QUOTA"].includes(progress.status) ||
                (progress.staged_enabled &&
                  progress.status === "WAITING_RATE_LIMIT")))) && (
            <div className="progress-actions">
              <Button asChild>
                <a href={reviewHref(id)}>Проверить совпадения</a>
              </Button>
            </div>
          )}
          {(hasMigrationReport(progress.status) ||
            !!progress.staged_revision) && (
            <div className="progress-actions">
              <Button asChild>
                <a href={reportHref(id)}>
                  {hasMigrationReport(progress.status)
                    ? "Открыть итоги"
                    : "Промежуточный отчёт"}
                </a>
              </Button>
            </div>
          )}
          <ProgressDetails progress={progress} />
          <Card className="form-card">
            <h2>Управление задачей</h2>
            {progress.search === null &&
              progress.phase === "MATCHING" &&
              ["PAUSED", "WAITING_RATE_LIMIT", "WAITING_QUOTA"].includes(
                progress.status,
              ) && (
                <>
                  <p>
                    Можно переключить оставшиеся треки на два прохода с паузой
                    перед расширенным поиском. Готовые решения сохранятся. Треки
                    с прерванным поиском потребуют ручной проверки. Вернуться к
                    прежнему режиму нельзя.
                  </p>
                  <Button
                    disabled={!!action}
                    onClick={() => void send("two-pass")}
                  >
                    Перейти на два прохода
                  </Button>
                </>
              )}
            {cancellable.has(progress.status) &&
              !(progress.staged_revision && progress.phase === "IMPORTING") && (
                <label className="choice">
                  <input
                    type="checkbox"
                    disabled={Boolean(action)}
                    checked={
                      action === "quota"
                        ? !progress.quota_auto_resume
                        : (progress.quota_auto_resume ?? false)
                    }
                    onChange={() => void send("quota")}
                  />
                  <span>
                    Автоматически продолжать после исчерпания квоты Spotify
                  </span>
                </label>
              )}
            <div className="progress-actions">
              {(running.has(progress.status) ||
                waiting.has(progress.status)) && (
                <Button
                  variant="outline"
                  disabled={Boolean(action)}
                  onClick={() => void send("pause")}
                >
                  Приостановить
                </Button>
              )}
              {(progress.status === "PAUSED" ||
                waiting.has(progress.status)) && (
                <Button
                  disabled={
                    Boolean(action) ||
                    Boolean(
                      progress.resume_at &&
                      Date.parse(progress.resume_at) > Date.now(),
                    )
                  }
                  onClick={() => void send("resume")}
                >
                  Продолжить
                </Button>
              )}
              {(progress.status === "FAILED" ||
                (progress.status === "AWAITING_REVIEW" &&
                  progress.counts.ERROR >
                    (progress.search?.exhausted ?? 0))) && (
                <Button
                  disabled={Boolean(action)}
                  onClick={() => void send("retry")}
                >
                  Повторить ошибки
                </Button>
              )}
              {cancellable.has(progress.status) && (
                <Button
                  variant="outline"
                  disabled={Boolean(action) || confirmCancel}
                  onClick={() => setConfirmCancel(true)}
                >
                  Отменить миграцию
                </Button>
              )}
              {!cancellable.has(progress.status) && (
                <p className="muted small">Нет доступных действий.</p>
              )}
            </div>
            {confirmCancel && cancellable.has(progress.status) && (
              <div className="cancel-confirmation">
                <p>
                  Остановить задачу? Уже добавленная музыка останется в Spotify.
                </p>
                <div className="progress-actions">
                  <Button
                    variant="destructive"
                    onClick={() => void send("cancel")}
                  >
                    Подтвердить отмену
                  </Button>
                  <Button
                    variant="outline"
                    onClick={() => setConfirmCancel(false)}
                  >
                    Назад
                  </Button>
                </div>
              </div>
            )}
            {action && (
              <p role="status" className="muted small">
                Применяем действие…
              </p>
            )}
            {actionError && <Notice message={actionError} />}
          </Card>
          {progress.spotify_usage && (
            <SpotifyStats usage={progress.spotify_usage} />
          )}
        </>
      )}
    </div>
  );
}

function quotaMessage(progress: MigrationProgress) {
  if (progress.auto_resume_pending)
    return "Квота Spotify исчерпана. Приложение само повторит операцию один раз. Вкладку можно закрыть.";
  if (!progress.resume_at)
    return "Квота Spotify исчерпана. Spotify не указал время восстановления. Продолжи вручную позже.";
  if (progress.staged_revision && progress.phase === "IMPORTING")
    return "Spotify ограничил запись. После ожидания продолжи порцию вручную.";
  if (progress.quota_auto_resume)
    return "Повторная попытка не сняла ограничение Spotify. После ожидания продолжи вручную.";
  return "Квота Spotify исчерпана. После ожидания продолжи вручную.";
}

function ProgressDetails({ progress }: { progress: MigrationProgress }) {
  const stage = phases[progress.phase];
  const percent =
    progress.total === null
      ? null
      : progress.total > 0
        ? Math.min(100, Math.floor((100 * progress.processed) / progress.total))
        : progress.status === "AWAITING_REVIEW" ||
            progress.status === "COMPLETED"
          ? 100
          : 0;
  const message =
    progress.status === "WAITING_QUOTA"
      ? quotaMessage(progress)
      : (messages[progress.status] ??
        (progress.error ? errorMessage(progress.error) : null));
  const conflict = progress.playlist_conflict;
  const current = progress.current_track;
  const importCounts = progress.import_counts;

  return (
    <>
      <Card className="form-card">
        <div className="progress-heading">
          <div>
            <p className="muted small">Текущий этап</p>
            <h2>{stage?.label ?? "Этап не определён"}</h2>
          </div>
          <MigrationStatus status={progress.status} />
        </div>
        {conflict && (
          <section role="alert">
            <h3>
              Запись остановлена ·{" "}
              <a
                href={`https://open.spotify.com/playlist/${conflict.target_id}`}
                target="_blank"
                rel="noreferrer"
              >
                {conflict.name}
              </a>
            </h3>
            {conflict.position === null ? (
              <p>
                Версия плейлиста изменилась, порядок треков совпадает. Повторный
                запуск подтвердит эту версию после сверки.
              </p>
            ) : (
              <>
                <p>
                  Ожидалось треков — {conflict.expected_count}, в Spotify —{" "}
                  {conflict.actual_count}.
                </p>
                <p>
                  Первое расхождение на позиции {conflict.position}. Ожидалось{" "}
                  <code>{conflict.expected ?? "конец списка"}</code>, в Spotify{" "}
                  <code>
                    {conflict.actual ??
                      (conflict.position > conflict.actual_count
                        ? "конец списка"
                        : "недоступный трек")}
                  </code>
                  .
                </p>
                <p>
                  Проверь изменения в Spotify. При повторном запуске приложение
                  заново сверит плейлист. Пока порядок отличается, запись не
                  продолжится.
                </p>
              </>
            )}
          </section>
        )}
        {progress.search && (
          <>
            <p>
              Проход {progress.search.pass_number} из 2 ·{" "}
              {progress.search.pass_number === 1
                ? "Основной поиск"
                : "Расширенный поиск"}
            </p>
            <p>
              Ожидают расширенного поиска{" "}
              {number.format(progress.search.extended_remaining)}
            </p>
            {progress.search.deferred &&
              progress.status === "PAUSED" &&
              progress.search.pass_number === 2 && (
                <p>
                  Расширенный поиск на паузе. Нажми «Продолжить», чтобы
                  запустить его.
                </p>
              )}
            {progress.search.exhausted > 0 && (
              <p>
                Исчерпали лимит попыток из-за ошибок{" "}
                {number.format(progress.search.exhausted)}
              </p>
            )}
          </>
        )}
        <div className="progress-numbers">
          <div>
            <p className="muted small">{stage?.unit ?? "Позиции"}</p>
            <strong>
              Обработано {number.format(progress.processed)}
              {progress.total !== null &&
                ` из ${number.format(progress.total)}`}
            </strong>
          </div>
          <span className="progress-percent">
            {percent === null ? "—" : `${percent}%`}
          </span>
        </div>
        {percent === null ? (
          <p className="muted small">Общий объём уточняется.</p>
        ) : (
          <progress aria-label="Прогресс этапа" max={100} value={percent} />
        )}
        <div className="progress-track">
          <span className="list-icon">
            <Music2 size={20} aria-hidden />
          </span>
          <div>
            <p className="muted small">Текущая композиция</p>
            <strong>
              {current?.title || (current ? "Без названия" : "—")}
            </strong>
            {Boolean(current?.artists.length) && (
              <p className="muted small">{current?.artists.join(", ")}</p>
            )}
          </div>
        </div>
        {(message || progress.resume_at) && (
          <div className="progress-wait">
            <Clock3 size={19} aria-hidden />
            <div>
              {message && <p>{message}</p>}
              {progress.resume_at && (
                <p className="small">
                  {progress.auto_resume_pending
                    ? "Автоматическая попытка"
                    : "Следующая попытка возможна с"}{" "}
                  <time dateTime={progress.resume_at}>
                    {dateTime.format(new Date(progress.resume_at))}
                  </time>
                </p>
              )}
            </div>
          </div>
        )}
      </Card>
      <Card className="form-card">
        <h2>Результаты сопоставления</h2>
        <Counters
          values={[
            ["Точные совпадения", progress.counts.MATCHED ?? 0],
            ["Спорные совпадения", progress.counts.REVIEW_REQUIRED ?? 0],
            ["Не найдено", progress.counts.NOT_FOUND ?? 0],
            ["Ошибки", progress.counts.ERROR ?? 0],
          ]}
        />
      </Card>
      {importCounts && (
        <Card className="form-card">
          <h2>Результаты импорта</h2>
          <Counters
            values={[
              ["Добавлено", importCounts.added],
              ["Уже есть", importCounts.already_present],
              ["Пропущено", importCounts.skipped],
              ["Не найдено", importCounts.not_found],
              ["Ошибки", importCounts.errors],
              [
                progress.status === "CANCELLED"
                  ? "Не обработано"
                  : "Ожидают импорта",
                importCounts.pending,
              ],
            ]}
          />
        </Card>
      )}
    </>
  );
}

function SpotifyStats({ usage }: { usage: SpotifyUsage }) {
  const ops = usage.operations;
  const attempts = Object.entries(usage.distribution);
  return (
    <Card className="form-card">
      <h2>Запросы к Spotify</h2>
      {Boolean(usage.mapping_hits) && (
        <p>
          Совпадений из кеша без поиска —{" "}
          {number.format(usage.mapping_hits ?? 0)}
        </p>
      )}
      {usage.search_passes?.["1"] !== undefined && (
        <p>
          Первый проход · {number.format(usage.search_passes["1"] ?? 0)} ·
          Второй проход · {number.format(usage.search_passes["2"] ?? 0)}
        </p>
      )}
      <p className="muted small">
        Обработано уникальных треков {number.format(usage.processed_tracks)} из{" "}
        {number.format(usage.unique_tracks)} · Позиций в коллекциях{" "}
        {number.format(usage.positions)}
      </p>
      {usage.historical_estimate !== null && (
        <p className="small">
          До включения счётчика было примерно{" "}
          {number.format(usage.historical_estimate)} поисковых запросов. Они не
          входят в статистику ниже.
        </p>
      )}
      <Counters
        values={[
          ["Всего запросов", usage.total],
          ["Автопоиск", ops.search],
          ["Треков с запросами", usage.searched_tracks],
          ...(usage.searches_per_track === null
            ? []
            : [
                ["Запросов на трек", usage.searches_per_track] as [
                  string,
                  number,
                ],
              ]),
        ]}
      />
      <details className="spotify-stats">
        <summary>Операции и повторы</summary>
        <Counters
          values={[
            ["Ручной подбор", ops.manual],
            ["Проверка лайков", ops.library],
            ["Запись", ops.write],
            ["Сверка плейлистов", ops.verify],
            ["OAuth и профиль", ops.oauth],
          ]}
        />
        <p className="muted small">
          Следующие показатели уже учтены в общем числе запросов.
        </p>
        <Counters
          values={[
            ["Повторы HTTP", usage.retries],
            ["После обновления токена", usage.after_refresh],
            ["Ограничения частоты", usage.rate_limited],
            ["Исчерпания квоты", usage.quota_exceeded],
          ]}
        />
        {usage.cache_hits > 0 && (
          <p>
            Выборов из сохранённых кандидатов без запроса —{" "}
            {number.format(usage.cache_hits)}
          </p>
        )}
      </details>
      {attempts.length > 0 && (
        <div>
          <h3>Автопоиск по числу попыток</h3>
          <p className="muted small">
            Среднее и распределение учитывают треки хотя бы с одним запросом
            автопоиска, включая незавершённые.
          </p>
          <table className="attempts-table">
            <thead>
              <tr>
                <th>Попыток на трек</th>
                <th>Треков</th>
              </tr>
            </thead>
            <tbody>
              {attempts.map(([n, count]) => (
                <tr key={n}>
                  <th scope="row">{n}</th>
                  <td>
                    <span
                      style={{
                        width: (count / usage.searched_tracks) * 100 + "%",
                      }}
                    />
                    {number.format(count)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Card>
  );
}
