import { ArrowRight, Search } from "lucide-react";
import { useEffect, useState, type FormEvent } from "react";
import { Notice } from "./accounts";
import { ApiRequestError, asMessage, errorMessage } from "./api";
import { Button } from "./components/ui/button";
import { Dialog } from "./components/ui/dialog";
import { reviewApi, type Candidate, type MatchDetail } from "./review-api";
import {
  matchLabels,
  reviewReasons,
  scoreLabel,
  SpotifyBrand,
  TrackDetails,
} from "./review-ui";

const criteriaLabels: Record<string, string> = {
  title: "Название",
  artists: "Исполнители",
  duration: "Длительность",
  album: "Альбом",
  version: "Версия",
};

function CandidateCard({
  candidate,
  selected,
  disabled,
  editable,
  offline,
  onChoose,
}: {
  candidate: Candidate;
  selected: boolean;
  disabled: boolean;
  editable: boolean;
  offline: boolean;
  onChoose: () => void;
}) {
  const available = candidate.is_playable !== false && !candidate.restriction;
  return (
    <li className={`review-candidate${selected ? " is-selected" : ""}`}>
      <TrackDetails track={candidate} offline={offline} />
      <div className="review-candidate-actions">
        <strong>
          {candidate.score == null
            ? "Оценка —"
            : `${scoreLabel(candidate.score)} / 100`}
        </strong>
        {selected ? (
          <span className="small">Текущий выбор</span>
        ) : (
          editable && (
            <Button
              size="sm"
              variant="outline"
              disabled={disabled || !available}
              onClick={onChoose}
            >
              Выбрать
            </Button>
          )
        )}
        {!available && <span className="small muted">Недоступен</span>}
      </div>
      {(Boolean(candidate.reasons?.length) ||
        Boolean(candidate.criteria?.length)) && (
        <details className="review-explanation">
          <summary>Почему такая оценка</summary>
          {candidate.reasons && candidate.reasons.length > 0 && (
            <ul>
              {candidate.reasons.map((reason) => (
                <li key={reason}>{reviewReasons[reason] ?? reason}</li>
              ))}
            </ul>
          )}
          {candidate.criteria && candidate.criteria.length > 0 && (
            <dl>
              {candidate.criteria.map((criterion) => (
                <div key={criterion.name}>
                  <dt>{criteriaLabels[criterion.name] ?? criterion.name}</dt>
                  <dd>
                    {scoreLabel(criterion.score)} · вес{" "}
                    {scoreLabel(criterion.effective_weight)}%
                  </dd>
                </div>
              ))}
            </dl>
          )}
        </details>
      )}
    </li>
  );
}

export function MatchReviewDialog({
  migrationId,
  initialMatchId,
  editable,
  waitMessage,
  onChanged,
  onClose,
}: {
  migrationId: number;
  initialMatchId: number;
  editable: boolean;
  waitMessage: string;
  onChanged: (trackId?: number) => void;
  onClose: () => void;
}) {
  const offline = Boolean(waitMessage);
  const [matchId, setMatchId] = useState(initialMatchId);
  const [detail, setDetail] = useState<MatchDetail | null>(null);
  const [query, setQuery] = useState("");
  const [reference, setReference] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [feedback, setFeedback] = useState("");
  const [attempt, setAttempt] = useState(0);
  const [atEnd, setAtEnd] = useState(false);
  // Keeps a double click from also choosing on the track that follows.
  const [settling, setSettling] = useState(false);
  const current = detail?.id === matchId ? detail : null;

  useEffect(() => {
    if (!settling || !current) return;
    const timer = setTimeout(() => setSettling(false), 500);
    return () => clearTimeout(timer);
  }, [settling, current]);

  useEffect(() => {
    const controller = new AbortController();
    reviewApi.match(matchId, controller.signal).then(
      (match) => {
        if (controller.signal.aborted) return;
        if (match.migration_id === migrationId) setDetail(match);
        else setError(errorMessage("match_not_found"));
      },
      (failure: unknown) => {
        if (!controller.signal.aborted) setError(asMessage(failure));
      },
    );
    return () => controller.abort();
  }, [matchId, migrationId, attempt]);

  async function change(
    operation: () => Promise<MatchDetail>,
    message: string | ((updated: MatchDetail) => string),
    selecting = false,
  ) {
    if (busy) return;
    setError("");
    setFeedback("");
    setBusy(true);
    try {
      const updated = await operation();
      setDetail(updated);
      setFeedback(typeof message === "string" ? message : message(updated));
      onChanged(updated.track.id);
      // A link queued for a later check is not a finished choice yet.
      if (
        selecting &&
        updated.status === "MATCHED" &&
        !updated.pending_spotify_id
      )
        await advance(
          updated.track.id,
          `Выбран трек для «${updated.track.title}».`,
        );
    } catch (failure) {
      if (
        failure instanceof ApiRequestError &&
        failure.code === "match_version_conflict"
      ) {
        setDetail(null);
        onChanged();
      }
      setError(asMessage(failure));
    } finally {
      setBusy(false);
    }
  }

  async function advance(trackId: number, done = "") {
    const result = await reviewApi.tracks(migrationId, {
      status: "attention",
      limit: 1,
      after_track_id: trackId,
    });
    const nextId = result.items[0]?.match?.id;
    if (nextId) {
      setQuery("");
      setReference("");
      setFeedback(done);
      if (done) setSettling(true);
      setMatchId(nextId);
    } else {
      setAtEnd(true);
      setFeedback(`${done} Дальше по списку треков для проверки нет.`.trim());
    }
  }

  async function next() {
    if (!current || busy) return;
    setError("");
    setFeedback("");
    setBusy(true);
    try {
      await advance(current.track.id);
    } catch (failure) {
      setError(asMessage(failure));
    } finally {
      setBusy(false);
    }
  }

  function search(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (offline) return;
    void change(
      () => reviewApi.search(matchId, query.trim(), current?.version),
      "Поиск завершён.",
    );
  }

  function chooseReference(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!reference.trim()) return;
    void change(
      async () => {
        const updated = await reviewApi.decide(matchId, {
          action: "select",
          version: current?.version,
          local_only: offline,
          spotify_track: reference.trim(),
        });
        setReference("");
        return updated;
      },
      (updated) =>
        updated.pending_spotify_id
          ? "Ссылка сохранена. Проверим её после возобновления поиска."
          : "Трек выбран.",
      true,
    );
  }

  return (
    <Dialog title="Проверка трека" busy={busy} onClose={onClose}>
      {!current && !error && (
        <p role="status" className="muted">
          Загружаем трек…
        </p>
      )}
      {error && <Notice message={error} />}
      {!current && error && (
        <Button
          size="sm"
          variant="outline"
          onClick={() => {
            setError("");
            setAttempt((value) => value + 1);
          }}
        >
          Загрузить ещё раз
        </Button>
      )}
      {current && (
        <>
          {offline && (
            <p className="small muted">
              {waitMessage} Новые ссылки проверим после возобновления.
            </p>
          )}
          {current.pending_spotify_id && (
            <p className="small break-all">
              Ожидает проверки · spotify:track:{current.pending_spotify_id}
            </p>
          )}
          <div className="review-comparison">
            <section aria-label="Оригинал">
              <h3>Оригинал</h3>
              <div className="review-source">
                <TrackDetails track={current.track} offline={offline} />
                <p className="small">
                  <strong>
                    {matchLabels[current.status] ?? current.status}
                  </strong>
                </p>
                {current.reasons.length > 0 && (
                  <ul className="review-reasons small muted">
                    {current.reasons.map((reason) => (
                      <li key={reason}>{reviewReasons[reason] ?? reason}</li>
                    ))}
                  </ul>
                )}
                {current.error && (
                  <p className="small muted">{errorMessage(current.error)}</p>
                )}
              </div>
            </section>
            <section aria-label="Кандидаты Spotify">
              <div className="review-candidates-heading">
                <h3>Кандидаты</h3>
                <SpotifyBrand />
              </div>
              {!current.candidates.length ? (
                <p className="muted">Кандидатов пока нет.</p>
              ) : (
                <ul className="review-candidates">
                  {current.candidates.slice(0, 5).map((candidate) => (
                    <CandidateCard
                      key={candidate.id}
                      candidate={candidate}
                      selected={current.target_track_id === candidate.id}
                      disabled={busy || settling}
                      offline={offline}
                      editable={editable}
                      onChoose={() =>
                        void change(
                          () =>
                            reviewApi.decide(matchId, {
                              action: "select",
                              version: current.version,
                              candidate_id: candidate.id,
                            }),
                          "Кандидат выбран.",
                          true,
                        )
                      }
                    />
                  ))}
                </ul>
              )}
            </section>
          </div>
          {editable && (
            <div className="review-forms">
              {!offline && (
                <form onSubmit={search}>
                  <label htmlFor="candidate-query">Поисковый запрос</label>
                  <div className="review-inline">
                    <input
                      id="candidate-query"
                      type="search"
                      value={query}
                      maxLength={512}
                      onChange={(event) => setQuery(event.target.value)}
                      placeholder="По умолчанию как в оригинале"
                    />
                    <Button
                      size="sm"
                      variant="outline"
                      type="submit"
                      disabled={busy}
                    >
                      <Search aria-hidden />
                      Найти
                    </Button>
                  </div>
                </form>
              )}
              <form onSubmit={chooseReference}>
                <label htmlFor="candidate-reference">
                  Ссылка или URI Spotify
                </label>
                <div className="review-inline">
                  <input
                    id="candidate-reference"
                    value={reference}
                    maxLength={512}
                    spellCheck={false}
                    onChange={(event) => setReference(event.target.value)}
                    placeholder="spotify:track:…"
                  />
                  <Button
                    size="sm"
                    variant="outline"
                    type="submit"
                    disabled={busy || !reference.trim()}
                  >
                    {offline ? "Сохранить ссылку" : "Выбрать по ссылке"}
                  </Button>
                </div>
              </form>
            </div>
          )}
          <div className="review-dialog-actions">
            {(current.status === "MATCHED" ||
              current.reasons.some((reason) =>
                reason.startsWith("cache_"),
              )) && (
              <Button
                variant="outline"
                disabled={busy}
                onClick={() =>
                  void change(
                    () => reviewApi.forget(matchId),
                    "Кеш этого трека очищен. Решение в текущей миграции сохранено.",
                  )
                }
              >
                Удалить из кеша
              </Button>
            )}
            {editable && current.status !== "SKIPPED" && (
              <Button
                variant="outline"
                disabled={busy}
                onClick={() =>
                  void change(
                    () =>
                      reviewApi.decide(matchId, {
                        action: "skip",
                        version: current.version,
                      }),
                    "Трек пропущен.",
                  )
                }
              >
                Пропустить трек
              </Button>
            )}
            {editable &&
              (current.manually_selected || current.pending_spotify_id) && (
                <Button
                  disabled={busy}
                  variant="outline"
                  onClick={() =>
                    void change(
                      () =>
                        reviewApi.decide(matchId, {
                          action: "reset",
                          version: current.version,
                        }),
                      "Решение отменено. Трек возвращён на проверку.",
                    )
                  }
                >
                  Отменить решение
                </Button>
              )}
            <Button disabled={busy || atEnd} onClick={() => void next()}>
              {offline &&
              !current.manually_selected &&
              !current.pending_spotify_id
                ? "Отложить"
                : "Следующий для проверки"}
              <ArrowRight aria-hidden />
            </Button>
          </div>
        </>
      )}
      {busy && (
        <p className="muted small" role="status">
          Выполняем запрос…
        </p>
      )}
      {feedback && (
        <p className="muted small" role="status">
          {feedback}
        </p>
      )}
    </Dialog>
  );
}
