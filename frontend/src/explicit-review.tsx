import { useState } from "react";
import { asMessage, post, request } from "./api";
import { Button } from "./components/ui/button";
import { Card } from "./components/ui/card";

type Preview = {
  token: string;
  total: number;
  known: number;
  undo: number;
  rows: {
    id: number;
    kind: "full" | "individual";
    source: string;
    target: string;
    spotify: string;
    score: number;
    album: string | null;
    explicit: boolean;
  }[];
};

export function ExplicitReview({
  id,
  changed,
}: {
  id: number;
  changed: () => void;
}) {
  const [view, setView] = useState<Preview>();
  const [checked, select] = useState<number[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const url = `/api/migrations/${id}/explicit`;
  async function run(
    action = "",
    choice?: { individual: number } | { ids: number[] },
  ) {
    setBusy(true);
    setError("");
    try {
      const result = action
        ? await post<Preview>(
            url + "/" + action,
            action === "refresh"
              ? undefined
              : { token: view?.token, ...choice },
          )
        : await request<Preview>(url);
      setView(result);
      select([]);
      if (action === "apply" || action === "undo") changed();
    } catch (e) {
      setError(asMessage(e));
    } finally {
      setBusy(false);
    }
  }
  const full = view?.rows.filter((x) => x.kind === "full") ?? [];
  const individual = view?.rows.filter((x) => x.kind === "individual") ?? [];
  return (
    <Card className="form-card">
      <details
        onToggle={(e) => {
          if (e.currentTarget.open && !busy) void run();
        }}
      >
        <summary className="cursor-pointer font-medium">
          Переоценка Explicit без запросов к Spotify
        </summary>
        <p className="my-3">
          Только треки, у которых оставалась одна причина проверки — неизвестная
          пометка Explicit. Обновление читает карточки Яндекса и не меняет
          выбор.
        </p>
        <div className="flex flex-wrap gap-2">
          <Button disabled={busy} onClick={() => run("refresh")}>
            Обновить из Яндекса
          </Button>
          <Button variant="outline" disabled={busy} onClick={() => run()}>
            Перечитать сохранённое
          </Button>
          {!!view?.undo && (
            <Button
              variant="outline"
              disabled={busy}
              onClick={() => run("undo")}
            >
              Отменить последнее подтверждение ({view.undo})
            </Button>
          )}
        </div>
        {busy && <p role="status">Обработка…</p>}
        {error && <p role="alert">{error}</p>}
        {view && (
          <>
            <p className="my-3">
              Пометка известна для {view.known} из {view.total}. Без предложения
              осталось {view.total - view.rows.length}. Отменить можно только
              последнее подтверждение до начала импорта.
            </p>
            {([full, individual] as const).map(
              (rows, index) =>
                rows.length > 0 && (
                  <section key={index} className="my-4">
                    <h3 className="font-semibold">
                      {index ? "Индивидуальная проверка" : "Полная выдача"} (
                      {rows.length})
                    </h3>
                    {index ? (
                      <p>
                        Старая выдача неполная. Совпали название, артисты и
                        альбом, длительность отличается максимум на две секунды.
                        Проверьте версию каждого трека.
                      </p>
                    ) : (
                      <>
                        <p>
                          После уточнения пометки алгоритм выбрал того же
                          кандидата первым.
                        </p>
                        <div className="my-2 flex flex-wrap gap-2">
                          <Button
                            variant="outline"
                            disabled={busy}
                            onClick={() =>
                              select(
                                checked.length === full.length
                                  ? []
                                  : full.map((x) => x.id),
                              )
                            }
                          >
                            {checked.length === full.length
                              ? "Снять отметки"
                              : "Выбрать полную выдачу"}
                          </Button>
                          <Button
                            disabled={busy || !checked.length}
                            onClick={() => run("apply", { ids: checked })}
                          >
                            Подтвердить выбранные ({checked.length})
                          </Button>
                        </div>
                      </>
                    )}
                    <ul className="max-h-80 overflow-auto divide-y">
                      {rows.map((row) => (
                        <li
                          className="flex flex-wrap items-center gap-3 py-2"
                          key={row.id}
                        >
                          {!index && (
                            <input
                              type="checkbox"
                              aria-label={row.source}
                              disabled={busy}
                              checked={checked.includes(row.id)}
                              onChange={(e) =>
                                select(
                                  e.target.checked
                                    ? [...checked, row.id]
                                    : checked.filter((k) => k !== row.id),
                                )
                              }
                            />
                          )}
                          <div className="min-w-0 flex-1 break-words">
                            {row.source} ·{" "}
                            {row.explicit ? "Explicit" : "Без Explicit"}
                            <br />
                            <a
                              className="underline"
                              target="_blank"
                              rel="noreferrer"
                              href={
                                "https://open.spotify.com/track/" + row.spotify
                              }
                            >
                              {row.target}
                            </a>{" "}
                            · {row.album} · {row.score}/100
                          </div>
                          {!!index && (
                            <Button
                              variant="outline"
                              disabled={busy}
                              onClick={() =>
                                run("apply", { individual: row.id })
                              }
                            >
                              Подтвердить трек
                            </Button>
                          )}
                        </li>
                      ))}
                    </ul>
                  </section>
                ),
            )}
          </>
        )}
      </details>
    </Card>
  );
}
