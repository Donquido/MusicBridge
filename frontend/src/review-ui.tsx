import { X } from "lucide-react";
import { useEffect, useRef, type ReactNode } from "react";
import spotifyBlack from "./assets/spotify-black.svg";
import spotifyWhite from "./assets/spotify-white.svg";
import { Button } from "./components/ui/button";
import type { Candidate, SourceTrack } from "./review-api";

export const matchLabels: Record<string, string> = {
  MATCHED: "Совпадение",
  REVIEW_REQUIRED: "Нужна проверка",
  NOT_FOUND: "Не найдено",
  UNAVAILABLE: "Недоступно",
  ERROR: "Ошибка",
  SKIPPED: "Пропущено",
  PENDING: "Ожидает поиска",
};

export const reviewReasons: Record<string, string> = {
  title_missing: "Не хватает названия",
  title_differs: "Названия различаются",
  artists_missing: "Не хватает данных об исполнителях",
  different_artist: "Исполнители различаются",
  artist_credits_differ: "Состав исполнителей различается",
  duration_missing: "Не хватает данных о длительности",
  duration_conflict: "Длительность сильно различается",
  duration_differs: "Длительность различается",
  version_conflict: "Версии записи различаются",
  version_missing: "Не хватает данных о версии",
  explicit_unknown: "Не удалось сверить признак explicit",
  isrc_conflict: "ISRC различаются",
  same_isrc: "ISRC совпадает",
  album_missing: "Не хватает данных об альбоме",
  album_differs: "Альбомы различаются",
  album_ignored_for_equivalent_isrc:
    "Различие альбомов не влияет на оценку при совпадающем ISRC",
  unavailable: "Трек недоступен",
  availability_unknown: "Доступность не подтверждена",
  below_auto_threshold: "Оценка ниже порога автоматического выбора",
  ambiguous_candidates: "У нескольких записей близкие оценки",
  higher_scoring_unavailable_candidate:
    "Трек с более высокой оценкой недоступен",
  manual_selection: "Выбрано вручную",
  manual_skip: "Пропущено вручную",
};

export const scoreFormat = new Intl.NumberFormat("ru-RU", {
  maximumFractionDigits: 1,
});

export function scoreLabel(score: number | null | undefined) {
  return score == null ? "—" : scoreFormat.format(score);
}

function safeHttps(value?: string | null, host?: string) {
  if (!value) return undefined;
  try {
    const url = new URL(value);
    if (
      url.protocol === "https:" &&
      !url.username &&
      !url.password &&
      (!host || url.host === host)
    )
      return url.href;
  } catch {
    return undefined;
  }
}

export function sourceHref(track: SourceTrack) {
  return (
    safeHttps(track.source_url, "music.yandex.ru") ??
    (/^\d+$/.test(track.source_id)
      ? `https://music.yandex.ru/track/${track.source_id}`
      : undefined)
  );
}

export function spotifyHref(track: Candidate) {
  const url = safeHttps(track.url, "open.spotify.com");
  if (
    url &&
    /^\/(?:intl-[a-z-]+\/)?track\/[A-Za-z0-9]+\/?$/i.test(new URL(url).pathname)
  )
    return url;
  if (/^[A-Za-z0-9]{22}$/.test(track.id))
    return `https://open.spotify.com/track/${track.id}`;
}

export function SpotifyBrand() {
  return (
    <span className="spotify-brand">
      <img
        className="spotify-logo-light"
        src={spotifyBlack}
        alt="Spotify"
        width={76}
      />
      <img
        className="spotify-logo-dark"
        src={spotifyWhite}
        alt="Spotify"
        width={76}
      />
    </span>
  );
}

const versionLabels: Record<string, string> = {
  live: "Концертная",
  remix: "Ремикс",
  remastered: "Ремастер",
  acoustic: "Акустическая",
  instrumental: "Инструментальная",
  radio_edit: "Радиоверсия",
  extended_mix: "Расширенная",
  sped_up: "Ускоренная",
  slowed: "Замедленная",
  demo: "Демо",
  cover: "Кавер",
  clean: "Цензурированная",
  explicit: "Explicit",
};

function durationLabel(milliseconds: number | null | undefined) {
  if (milliseconds == null) return "—";
  const seconds = Math.round(milliseconds / 1000);
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
}

export function TrackDetails({ track }: { track: SourceTrack | Candidate }) {
  const source = "title" in track;
  const title = source ? track.title : track.name;
  const href = source ? sourceHref(track) : spotifyHref(track);
  const cover = safeHttps(track.cover_url);
  const versions =
    (source && track.version) ||
    track.versions
      ?.map((version) => versionLabels[version] ?? version)
      .join(", ");
  return (
    <div className="review-track">
      {cover && (
        <img
          className="review-cover"
          src={cover}
          alt=""
          width={68}
          height={68}
          loading="lazy"
          referrerPolicy="no-referrer"
        />
      )}
      <div>
        <h4>{title || "Без названия"}</h4>
        <p className="muted small">
          {track.artists.join(", ") || "Исполнитель неизвестен"}
        </p>
        <dl>
          <div>
            <dt>Альбом</dt>
            <dd>{track.album || "—"}</dd>
          </div>
          <div>
            <dt>Длительность</dt>
            <dd>{durationLabel(track.duration_ms)}</dd>
          </div>
          <div>
            <dt>Версия</dt>
            <dd>{versions || "—"}</dd>
          </div>
        </dl>
        {href && (
          <a
            className="review-link small"
            href={href}
            target="_blank"
            rel="noreferrer"
          >
            {source ? "Открыть в Яндекс Музыке" : "Открыть в Spotify"}
          </a>
        )}
      </div>
    </div>
  );
}

export function ReviewDialog({
  children,
  title,
  busy,
  onClose,
}: {
  children: ReactNode;
  title: string;
  busy: boolean;
  onClose: () => void;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const dialog = ref.current;
    dialog?.showModal();
    return () => dialog?.close();
  }, []);
  return (
    <dialog
      className="review-dialog"
      ref={ref}
      aria-labelledby="review-dialog-title"
      onCancel={(event) => {
        event.preventDefault();
        if (!busy) onClose();
      }}
    >
      <div className="review-dialog-heading">
        <h2 id="review-dialog-title">{title}</h2>
        <Button
          type="button"
          size="icon-sm"
          variant="ghost"
          aria-label="Закрыть"
          disabled={busy}
          onClick={onClose}
        >
          <X aria-hidden />
        </Button>
      </div>
      {children}
    </dialog>
  );
}
