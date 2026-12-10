import { useEffect, useState } from "react";
import { Notice } from "./accounts";
import { asMessage, describeConnection, type Connection } from "./api";
import { Button } from "./components/ui/button";
import { Card } from "./components/ui/card";
import { Dialog } from "./components/ui/dialog";
import { reportApi } from "./report-api";

type Cleanup =
  | { kind: "account"; account: Connection }
  | { kind: "history"; id: number; sourcePositions: number }
  | { kind: "all" };

const number = new Intl.NumberFormat("ru-RU");

export function CleanupDialog({
  target,
  onDone,
  onClose,
}: {
  target: Cleanup;
  onDone: () => void;
  onClose: () => void;
}) {
  const account = target.kind === "account" ? target.account : null;
  const connectionId = account?.id;
  const singleHistory = target.kind === "history";
  const [scope, setScope] = useState<{
    connections: number;
    migrations: number;
  } | null>(null);
  const [scopeError, setScopeError] = useState("");
  const [failure, setFailure] = useState("");
  const [pending, setPending] = useState(false);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    if (singleHistory) return;
    const controller = new AbortController();
    reportApi.scope(connectionId, controller.signal).then(
      (result) => {
        if (!controller.signal.aborted) setScope(result);
      },
      (error: unknown) => {
        if (!controller.signal.aborted) setScopeError(asMessage(error));
      },
    );
    return () => controller.abort();
  }, [singleHistory, connectionId, attempt]);

  const ready = singleHistory || scope !== null;
  const title = account
    ? "Отключить аккаунт"
    : singleHistory
      ? "Удалить запись истории"
      : "Очистить локальные данные";

  async function remove() {
    if (!ready || pending) return;
    setPending(true);
    setFailure("");
    try {
      if (target.kind === "account")
        await reportApi.disconnect(target.account.id);
      else if (target.kind === "history")
        await reportApi.deleteHistory(target.id);
      else await reportApi.clearData();
      onDone();
    } catch (error) {
      setFailure(asMessage(error));
      if (!singleHistory) {
        setScope(null);
        setScopeError("");
        setAttempt((value) => value + 1);
      }
    } finally {
      setPending(false);
    }
  }

  return (
    <Dialog compact title={title} busy={pending} onClose={onClose}>
      {account && (
        <p>
          <strong>{describeConnection(account)}</strong> ·{" "}
          {account.provider === "spotify" ? "Spotify" : "Яндекс Музыка"}
        </p>
      )}
      {target.kind === "history" ? (
        <p>
          Будут удалены миграция №{target.id}, её совпадения и отчёт. Исходных
          позиций в отчёте: {number.format(target.sourcePositions)}.
        </p>
      ) : (
        <>
          <p>
            {account
              ? "Будут удалены сохранённые токены аккаунта и связанные с ним миграции."
              : "Будут удалены все сохранённые токены, история миграций, локальные сведения о треках, совпадения и отчёты."}{" "}
            Незавершённые задачи из этого списка остановятся.
          </p>
          {scope && (
            <dl className="progress-counters">
              <div>
                <dt>Подключения</dt>
                <dd>{number.format(scope.connections)}</dd>
              </div>
              <div>
                <dt>Миграции</dt>
                <dd>{number.format(scope.migrations)}</dd>
              </div>
            </dl>
          )}
          {!scope && !scopeError && (
            <p className="muted small" role="status">
              Уточняем объём данных…
            </p>
          )}
          {scopeError && (
            <>
              <Notice message={scopeError} />
              <Button
                variant="outline"
                size="sm"
                onClick={() => {
                  setScopeError("");
                  setAttempt((value) => value + 1);
                }}
              >
                Проверить ещё раз
              </Button>
            </>
          )}
        </>
      )}
      <p className="muted small">
        Треки и плейлисты в музыкальных сервисах сохранятся.
      </p>
      {failure && <Notice message={failure} />}
      <div className="review-dialog-actions">
        <Button variant="outline" disabled={pending} onClick={onClose}>
          Назад
        </Button>
        <Button
          variant="destructive"
          disabled={!ready || pending}
          onClick={() => void remove()}
        >
          {pending
            ? "Удаляем…"
            : account
              ? "Подтвердить отключение"
              : "Подтвердить удаление"}
        </Button>
      </div>
    </Dialog>
  );
}

export function LocalDataSection({ onCleared }: { onCleared: () => void }) {
  const [confirm, setConfirm] = useState(false);
  const [cleared, setCleared] = useState(false);
  return (
    <section className="section" aria-labelledby="local-data-title">
      <div className="section-heading">
        <h2 id="local-data-title">Локальные данные</h2>
      </div>
      <Card className="form-card local-data-card">
        <p className="muted">
          Сохранённые подключения, история и отчёты MusicBridge.
        </p>
        <Button
          variant="outline"
          onClick={() => {
            setCleared(false);
            setConfirm(true);
          }}
        >
          Очистить локальные данные
        </Button>
      </Card>
      {cleared && (
        <p className="success" role="status">
          Локальные данные удалены.
        </p>
      )}
      {confirm && (
        <CleanupDialog
          target={{ kind: "all" }}
          onClose={() => setConfirm(false)}
          onDone={() => {
            setConfirm(false);
            setCleared(true);
            onCleared();
          }}
        />
      )}
    </section>
  );
}
