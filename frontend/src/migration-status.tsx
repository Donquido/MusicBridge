export function migrationHref(id: number) {
  return `#migration/${id}`;
}

export function reviewHref(id: number) {
  return `${migrationHref(id)}/review`;
}

export function reportHref(id: number) {
  return `${migrationHref(id)}/report`;
}

const reportStates = new Set([
  "COMPLETED",
  "COMPLETED_WITH_ERRORS",
  "FAILED",
  "CANCELLED",
]);

export function hasMigrationReport(status: string) {
  return reportStates.has(status);
}

const statusLabels: Record<string, string> = {
  CREATED: "Черновик",
  FETCHING: "Чтение коллекций",
  MATCHING: "Поиск совпадений",
  AWAITING_REVIEW: "Нужна проверка",
  READY: "Готово к импорту",
  IMPORTING: "Импорт",
  COMPLETED: "Завершена",
  COMPLETED_WITH_ERRORS: "Завершена с ошибками",
  PAUSED: "На паузе",
  WAITING_RATE_LIMIT: "Ожидание Spotify",
  WAITING_QUOTA: "Ожидание квоты Spotify",
  WAITING_PLAYLIST_RESOLUTION: "Нужно подтвердить плейлист",
  FAILED: "Ошибка",
  CANCELLED: "Отменена",
};

export function MigrationStatus({ status }: { status: string }) {
  const tone =
    status === "FAILED" || status === "COMPLETED_WITH_ERRORS"
      ? "red"
      : status === "CREATED" || status === "CANCELLED"
        ? "neutral"
        : "green";
  return (
    <span className={`status-pill ${tone}`}>
      {statusLabels[status] ?? "Статус неизвестен"}
    </span>
  );
}
