import {
  Activity,
  ArrowRight,
  AudioLines,
  ChevronLeft,
  ChevronRight,
  Clock3,
  History as HistoryIcon,
  LayoutGrid,
  ListMusic,
  Moon,
  Plus,
  RefreshCw,
  Sun,
} from "lucide-react";
import { useEffect, useState } from "react";
import { Accounts, Notice } from "./accounts";
import {
  api,
  asMessage,
  describeConnection,
  errorMessage,
  type Connection,
  type History,
  type Migration,
} from "./api";
import { Button } from "./components/ui/button";
import { Card } from "./components/ui/card";
import { CleanupDialog, LocalDataSection } from "./local-data";
import {
  hasMigrationReport,
  migrationHref,
  MigrationStatus,
  reportHref,
} from "./migration-status";
import { ProgressScreen } from "./migration-progress";
import { MigrationReview } from "./migration-review";
import { MigrationResults } from "./migration-report";
import { NewMigration } from "./new-migration";

const pages = [
  { id: "overview", title: "Обзор", icon: LayoutGrid },
  { id: "new", title: "Новая миграция", icon: Plus },
  { id: "history", title: "История", icon: HistoryIcon },
] as const;
type Page = (typeof pages)[number]["id"];
type Theme = "light" | "dark";
const pageSize = 10;
const dateFormat = new Intl.DateTimeFormat("ru-RU", {
  dateStyle: "medium",
  timeStyle: "short",
});

function readPage():
  Page | { id: number; view: "progress" | "review" | "report" } {
  const page = window.location.hash.slice(1);
  const migration = /^migration\/([1-9]\d*)(?:\/(review|report))?$/.exec(page);
  if (migration && Number.isSafeInteger(Number(migration[1]))) {
    return {
      id: Number(migration[1]),
      view:
        migration[2] === "report"
          ? "report"
          : migration[2] === "review"
            ? "review"
            : "progress",
    };
  }
  return pages.find((item) => item.id === page)?.id ?? "overview";
}

function readTheme(): Theme {
  const saved = localStorage.getItem("musicbridge-theme");
  if (saved === "light" || saved === "dark") return saved;
  return window.matchMedia("(prefers-color-scheme: dark)").matches
    ? "dark"
    : "light";
}

function readCallback() {
  const params = new URLSearchParams(window.location.search);
  const error = params.get("spotify_error");
  if (error) return { error: true, text: errorMessage(error) };
  if (params.get("spotify") === "connected")
    return { error: false, text: "Spotify подключён." };
  return null;
}

function ActiveMigration({
  migration,
  loading,
}: {
  migration: Migration | null;
  loading: boolean;
}) {
  return (
    <section className="section" aria-labelledby="active-title">
      <div className="section-heading">
        <h2 id="active-title">Активная задача</h2>
      </div>
      <Card className="active-card-shell">
        {migration ? (
          <a
            className="active-card migration-link"
            href={migrationHref(migration.id)}
          >
            <span className="list-icon">
              <Activity size={21} aria-hidden />
            </span>
            <div className="row-label">
              <strong>Миграция №{migration.id}</strong>
              <time className="muted small" dateTime={migration.created_at}>
                {dateFormat.format(new Date(migration.created_at))}
              </time>
            </div>
            <MigrationStatus status={migration.status} />
          </a>
        ) : (
          <div className="active-card">
            <span className="list-icon">
              <Activity size={21} aria-hidden />
            </span>
            <p className="muted" role={loading ? "status" : undefined}>
              {loading ? "Проверяем задачи…" : "Нет активных задач"}
            </p>
          </div>
        )}
      </Card>
    </section>
  );
}

function MigrationHistory({
  history,
  failure,
  loading,
  onPage,
}: {
  history: History | null;
  failure: string;
  loading: boolean;
  onPage: (offset: number) => void;
}) {
  return (
    <section className="section" aria-labelledby="history-title">
      <div className="section-heading">
        <h2 id="history-title">История миграций</h2>
        {history && history.total > 0 && (
          <span className="muted small">Всего: {history.total}</span>
        )}
      </div>
      {failure && <Notice message={failure} />}
      {!history && loading && (
        <p className="muted" role="status">
          Загружаем историю…
        </p>
      )}
      {history && (
        <Card className="history-card" aria-busy={loading}>
          {history.items.length === 0 ? (
            <div className="history-empty">
              <span className="list-icon">
                <ListMusic size={20} aria-hidden />
              </span>
              <div>
                <h3>Миграций пока нет</h3>
                <p className="muted small">Запущенные задачи появятся здесь.</p>
              </div>
            </div>
          ) : (
            <ul>
              {history.items.map((migration) => (
                <li key={migration.id}>
                  <a
                    className="history-row migration-link"
                    href={
                      hasMigrationReport(migration.status)
                        ? reportHref(migration.id)
                        : migrationHref(migration.id)
                    }
                  >
                    <span className="list-icon">
                      <Clock3 size={18} aria-hidden />
                    </span>
                    <div className="row-label">
                      <strong>Миграция №{migration.id}</strong>
                      <time
                        className="muted small"
                        dateTime={migration.created_at}
                      >
                        {dateFormat.format(new Date(migration.created_at))}
                      </time>
                    </div>
                    <MigrationStatus status={migration.status} />
                  </a>
                </li>
              ))}
            </ul>
          )}
          {history.total > pageSize && (
            <div className="pagination">
              <Button
                size="icon-sm"
                variant="outline"
                aria-label="Предыдущая страница"
                disabled={loading || history.offset === 0}
                onClick={() => onPage(Math.max(0, history.offset - pageSize))}
              >
                <ChevronLeft aria-hidden />
              </Button>
              <span className="muted small">
                {history.offset + 1}–
                {Math.min(history.offset + history.items.length, history.total)}{" "}
                из {history.total}
              </span>
              <Button
                size="icon-sm"
                variant="outline"
                aria-label="Следующая страница"
                disabled={loading || history.offset + pageSize >= history.total}
                onClick={() => onPage(history.offset + pageSize)}
              >
                <ChevronRight aria-hidden />
              </Button>
            </div>
          )}
        </Card>
      )}
    </section>
  );
}

export function App() {
  const [page, setPage] = useState(readPage);
  const migration = typeof page === "string" ? null : page;
  const viewingMigration = migration !== null;
  const [theme, setTheme] = useState(readTheme);
  const [callback] = useState(readCallback);
  const [connections, setConnections] = useState<Connection[] | null>(null);
  const [disconnect, setDisconnect] = useState<Connection | null>(null);
  const [accountMessage, setAccountMessage] = useState("");
  const [history, setHistory] = useState<History | null>(null);
  const [connectionError, setConnectionError] = useState("");
  const [historyError, setHistoryError] = useState("");
  const [loadingConnections, setLoadingConnections] = useState(true);
  const [loadingHistory, setLoadingHistory] = useState(true);
  const [offset, setOffset] = useState(0);
  const [revision, setRevision] = useState(0);

  useEffect(() => {
    function onNavigate() {
      setPage(readPage());
      window.scrollTo(0, 0);
    }
    window.addEventListener("hashchange", onNavigate);
    return () => window.removeEventListener("hashchange", onNavigate);
  }, []);

  useEffect(() => {
    if (callback) {
      const current = new URL(window.location.href);
      current.searchParams.delete("spotify");
      current.searchParams.delete("spotify_error");
      window.history.replaceState(null, "", current);
    }
  }, [callback]);

  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    document.documentElement.classList.toggle("dark", theme === "dark");
    localStorage.setItem("musicbridge-theme", theme);
  }, [theme]);

  useEffect(() => {
    if (viewingMigration) return;
    const controller = new AbortController();
    setLoadingConnections(true);
    setConnectionError("");
    api
      .connections(controller.signal)
      .then(setConnections, (error: unknown) => {
        if (!controller.signal.aborted) setConnectionError(asMessage(error));
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoadingConnections(false);
      });
    return () => controller.abort();
  }, [revision, viewingMigration]);

  useEffect(() => {
    if (viewingMigration) return;
    const controller = new AbortController();
    setLoadingHistory(true);
    setHistoryError("");
    api
      .history(offset, pageSize, controller.signal)
      .then(setHistory, (error: unknown) => {
        if (!controller.signal.aborted) setHistoryError(asMessage(error));
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoadingHistory(false);
      });
    return () => controller.abort();
  }, [offset, revision, viewingMigration]);

  function refresh() {
    setRevision((value) => value + 1);
  }

  function onStarted(id: number) {
    setOffset(0);
    window.location.hash = migrationHref(id);
  }

  const pageTitle = migration
    ? { review: "Проверка", report: "Итоги", progress: "Прогресс" }[
        migration.view
      ]
    : pages.find((item) => item.id === page)?.title;
  const themeLabel =
    theme === "dark" ? "Включить светлую тему" : "Включить тёмную тему";
  const historyView = (
    <MigrationHistory
      history={history}
      loading={loadingHistory}
      failure={historyError}
      onPage={setOffset}
    />
  );

  return (
    <div className="workspace">
      <aside className="sidebar">
        <a className="brand" href="#overview">
          <span>
            <AudioLines size={21} aria-hidden />
          </span>
          MusicBridge
        </a>
        <nav aria-label="Основное меню">
          {pages.map(({ id, title, icon: Icon }) => (
            <a
              key={id}
              href={`#${id}`}
              aria-current={page === id ? "page" : undefined}
            >
              <Icon size={18} aria-hidden />
              {title}
            </a>
          ))}
        </nav>
      </aside>

      <main className="content" id="main">
        <div className="topbar">
          <span>{pageTitle}</span>
          <div className="toolbar">
            <Button
              variant="ghost"
              size="icon-sm"
              aria-label="Обновить данные"
              title="Обновить данные"
              onClick={refresh}
              disabled={
                !viewingMigration && (loadingConnections || loadingHistory)
              }
            >
              <RefreshCw aria-hidden />
            </Button>
            <Button
              variant="outline"
              size="icon-sm"
              aria-label={themeLabel}
              title={themeLabel}
              onClick={() => setTheme(theme === "dark" ? "light" : "dark")}
            >
              {theme === "dark" ? <Sun aria-hidden /> : <Moon aria-hidden />}
            </Button>
          </div>
        </div>

        {page === "overview" && (
          <>
            <header className="hero">
              <div className="hero-inner">
                <h1>
                  Перенос
                  <br />
                  медиатеки
                </h1>
                <p>Плейлисты и любимые треки из Яндекс Музыки в Spotify.</p>
                <Button asChild size="lg" className="hero-button">
                  <a href="#new">
                    Новая миграция
                    <ArrowRight aria-hidden />
                  </a>
                </Button>
              </div>
            </header>
            {callback &&
              (callback.error ? (
                <Notice message={callback.text} />
              ) : (
                <p className="success" role="status">
                  {callback.text}
                </p>
              ))}
            <Accounts
              connections={connections}
              loading={loadingConnections}
              failure={connectionError}
              onConnect={() => {
                setAccountMessage("");
                refresh();
              }}
              onDisconnect={(account) => {
                setAccountMessage("");
                setDisconnect(account);
              }}
            />
            {accountMessage && (
              <p className="success" role="status">
                {accountMessage}
              </p>
            )}
            {disconnect && (
              <CleanupDialog
                target={{ kind: "account", account: disconnect }}
                onClose={() => setDisconnect(null)}
                onDone={() => {
                  setAccountMessage(
                    `Аккаунт «${describeConnection(disconnect)}» отключён.`,
                  );
                  setDisconnect(null);
                  setOffset(0);
                  refresh();
                }}
              />
            )}
            {!historyError && (
              <ActiveMigration
                migration={history?.active ?? null}
                loading={loadingHistory}
              />
            )}
            {historyView}
            <LocalDataSection
              onCleared={() => {
                setAccountMessage("");
                setOffset(0);
                refresh();
              }}
            />
          </>
        )}
        {migration?.view === "progress" && (
          <ProgressScreen
            key={migration.id}
            id={migration.id}
            revision={revision}
          />
        )}
        {migration?.view === "review" && (
          <MigrationReview
            key={migration.id}
            id={migration.id}
            revision={revision}
          />
        )}
        {migration?.view === "report" && (
          <MigrationResults
            key={migration.id}
            id={migration.id}
            revision={revision}
            onRemoved={() => {
              setOffset(0);
              refresh();
              window.location.hash = "history";
            }}
          />
        )}
        {page === "history" && (
          <div className="subpage">
            <h1>История</h1>
            {historyView}
          </div>
        )}
        {page === "new" && (
          <div className="subpage">
            <h1>Новая миграция</h1>
            <p className="intro muted">
              Выбери аккаунты и коллекции для переноса.
            </p>
            {connectionError && <Notice message={connectionError} />}
            {!connections && loadingConnections && (
              <p role="status" className="muted">
                Загружаем подключения…
              </p>
            )}
            {connections && (
              <NewMigration connections={connections} onStarted={onStarted} />
            )}
          </div>
        )}
      </main>
    </div>
  );
}
