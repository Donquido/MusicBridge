import { ArrowLeft, ArrowUpRight, Download, Trash2 } from "lucide-react";
import { useEffect, useState } from "react";
import { Notice } from "./accounts";
import { asMessage, errorMessage } from "./api";
import { Button } from "./components/ui/button";
import { Card } from "./components/ui/card";
import { CleanupDialog } from "./local-data";
import { hasMigrationReport, migrationHref } from "./migration-status";
import {
  reportApi,
  type MigrationReport,
  type ReportFormat,
} from "./report-api";
import { SpotifyBrand } from "./review-ui";

const number = new Intl.NumberFormat("ru-RU");
const date = new Intl.DateTimeFormat("ru-RU", {
  dateStyle: "medium",
  timeStyle: "short",
});

function resultMessage(report: MigrationReport) {
  const { status, counts } = report;
  if (status === "CANCELLED")
    return {
      title: "Миграция отменена",
      tone: "neutral",
      detail: "В отчёте учтено, что успело перенестись до отмены.",
    };
  if (status === "FAILED" && !counts.added && !counts.already_present)
    return { title: "Миграция остановилась с ошибкой", tone: "error" };
  if (!hasMigrationReport(status))
    return { title: "Промежуточный отчёт", tone: "neutral" };
  if (
    status !== "COMPLETED" ||
    counts.errors ||
    counts.not_found ||
    counts.skipped ||
    counts.pending
  )
    return { title: "Перенос выполнен частично", tone: "neutral" };
  return { title: "Перенос завершён", tone: "success" };
}

function playlistLink(url: string | null) {
  return url &&
    /^https:\/\/open\.spotify\.com\/playlist\/[a-z\d]{22}$/i.test(url)
    ? url
    : null;
}

function Counts({ items }: { items: [string, number][] }) {
  return (
    <dl className="progress-counters">
      {items.map(([label, count]) => (
        <div key={label}>
          <dt>{label}</dt>
          <dd>{number.format(count)}</dd>
        </div>
      ))}
    </dl>
  );
}

export function MigrationResults({
  id,
  revision,
  onRemoved,
}: {
  id: number;
  revision: number;
  onRemoved: () => void;
}) {
  const [report, setReport] = useState<MigrationReport | null>(null);
  const [failure, setFailure] = useState("");
  const [exportError, setExportError] = useState("");
  const [exporting, setExporting] = useState<ReportFormat | null>(null);
  const [confirm, setConfirm] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    setReport(null);
    setFailure("");
    setExportError("");
    reportApi.report(id, controller.signal).then(
      (result) => {
        if (!controller.signal.aborted) setReport(result);
      },
      (error: unknown) => {
        if (!controller.signal.aborted) setFailure(asMessage(error));
      },
    );
    return () => controller.abort();
  }, [id, revision]);

  async function download(format: ReportFormat) {
    if (exporting) return;
    setExportError("");
    setExporting(format);
    try {
      await reportApi.download(id, format);
    } catch (error) {
      setExportError(asMessage(error));
    } finally {
      setExporting(null);
    }
  }

  const result = report ? resultMessage(report) : null;
  const counts = report?.counts;

  return (
    <div className="subpage progress-page result-page">
      <a className="progress-back small" href="#history">
        <ArrowLeft size={17} aria-hidden />К истории
      </a>
      <h1>Итоги миграции №{id}</h1>
      {failure && <Notice message={failure} />}
      {!report && !failure && (
        <p className="muted" role="status">
          Загружаем отчёт…
        </p>
      )}
      {report && result && counts && (
        <>
          <Card className={`form-card result-status ${result.tone}`}>
            <h2>{result.title}</h2>
            {report.completed_at && (
              <time className="small" dateTime={report.completed_at}>
                {date.format(new Date(report.completed_at))}
              </time>
            )}
            {result.detail && <p>{result.detail}</p>}
            {report.error && report.status !== "CANCELLED" && (
              <p>{errorMessage(report.error)}</p>
            )}
          </Card>
          <Card className="form-card">
            <h2>Исходные данные</h2>
            <Counts
              items={[
                ["Уникальные исходные треки", report.unique_source_tracks],
                ["Исходные позиции", report.source_positions],
                ["Позиции по назначениям", report.destination_positions],
              ]}
            />
          </Card>
          <Card className="form-card">
            <h2>Результаты по назначениям</h2>
            <Counts
              items={[
                ["Добавлено", counts.added],
                ["Уже были в Spotify", counts.already_present],
                ["Пропущено", counts.skipped],
                ["Не найдено", counts.not_found],
                ["Ошибки", counts.errors],
                ["Ожидают импорта", counts.pending],
              ]}
            />
          </Card>
          {report.destinations.length > 0 && (
            <Card className="form-card">
              <div className="review-candidates-heading">
                <h2>Коллекции в Spotify</h2>
                <SpotifyBrand />
              </div>
              <ul className="result-destinations">
                {report.destinations.map((destination) => {
                  const href = playlistLink(destination.playlist_url);
                  return (
                    <li key={`${destination.playlist_id}-${destination.kind}`}>
                      {href ? (
                        <a
                          className="review-link"
                          href={href}
                          target="_blank"
                          rel="noreferrer"
                        >
                          {destination.name}
                          <ArrowUpRight size={15} aria-hidden />
                        </a>
                      ) : (
                        <strong>{destination.name}</strong>
                      )}
                      <span className="muted small">
                        {number.format(destination.counts.added)} добавлено ·{" "}
                        {number.format(destination.total_positions)} позиций
                      </span>
                    </li>
                  );
                })}
              </ul>
            </Card>
          )}
          <Card className="form-card">
            <h2>Отчёт</h2>
            <div className="progress-actions">
              <Button
                variant="outline"
                disabled={exporting !== null}
                onClick={() => void download("csv")}
              >
                <Download aria-hidden />
                Скачать CSV
              </Button>
              <Button
                variant="outline"
                disabled={exporting !== null}
                onClick={() => void download("json")}
              >
                <Download aria-hidden />
                Скачать JSON
              </Button>
            </div>
            {exporting && (
              <p role="status" className="muted small">
                Готовим файл…
              </p>
            )}
            {exportError && <Notice message={exportError} />}
          </Card>
          <div className="progress-actions">
            <Button asChild variant="outline">
              <a href={migrationHref(id)}>К прогрессу</a>
            </Button>
            {hasMigrationReport(report.status) && (
              <Button variant="outline" onClick={() => setConfirm(true)}>
                <Trash2 aria-hidden />
                Удалить запись истории
              </Button>
            )}
          </div>
          {confirm && (
            <CleanupDialog
              target={{
                kind: "history",
                id,
                sourcePositions: report.source_positions,
              }}
              onClose={() => setConfirm(false)}
              onDone={onRemoved}
            />
          )}
        </>
      )}
    </div>
  );
}
