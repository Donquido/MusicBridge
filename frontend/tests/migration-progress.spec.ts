import { expect, test, type Page } from "@playwright/test";
import type { MigrationAction, MigrationProgress } from "../src/api";

const sample: MigrationProgress = {
  id: 9,
  status: "MATCHING",
  phase: "MATCHING",
  total: 8,
  processed: 5,
  counts: { MATCHED: 2, REVIEW_REQUIRED: 1, NOT_FOUND: 1, ERROR: 1 },
  import_counts: null,
  current_track: { title: "Трек для проверки", artists: ["Исполнитель"] },
  error: null,
  resume_at: null,
};
const progressPath = "/api/migrations/9/progress";

async function mockProgress(page: Page, initial: MigrationProgress = sample) {
  let snapshot = initial;
  let reads = 0;
  let nextError: string | null = null;
  let nextReadError = false;
  const actions: string[] = [];
  const statuses: Record<MigrationAction, string> = {
    pause: "PAUSED",
    resume: "MATCHING",
    cancel: "CANCELLED",
    retry: "MATCHING",
  };
  await page.route("**/api/**", async (route) => {
    const { pathname } = new URL(route.request().url());
    const method = route.request().method();
    if (pathname === "/api/connections" && method === "GET") {
      return route.fulfill({ json: [] });
    }
    if (pathname === "/api/migrations" && method === "GET") {
      const row = {
        id: snapshot.id,
        status: snapshot.status,
        created_at: "2026-12-10T10:00:00Z",
        completed_at: null,
      };
      return route.fulfill({
        json: { offset: 0, total: 1, active: row, items: [row] },
      });
    }
    if (pathname === progressPath && method === "GET") {
      reads += 1;
      if (nextReadError) {
        nextReadError = false;
        return route.abort("connectionfailed");
      }
      return route.fulfill({ json: snapshot });
    }
    if (pathname === "/api/migrations/9/two-pass" && method === "POST") {
      expect(route.request().postDataJSON()).toEqual({ defer_extended: true });
      snapshot = {
        ...snapshot,
        search: {
          pass_number: 1,
          extended_remaining: 0,
          deferred: true,
          exhausted: 0,
        },
      };
      return route.fulfill({ json: snapshot });
    }
    if (
      pathname === "/api/migrations/9/quota-auto-resume" &&
      method === "POST"
    ) {
      const enabled = route.request().postDataJSON().enabled;
      snapshot = {
        ...snapshot,
        quota_auto_resume: enabled,
        auto_resume_pending:
          enabled &&
          snapshot.status === "WAITING_QUOTA" &&
          !!snapshot.resume_at,
      };
      return route.fulfill({
        json: {
          quota_auto_resume: enabled,
          auto_resume_pending: snapshot.auto_resume_pending,
        },
      });
    }
    const action = pathname.split("/").at(-1) as MigrationAction;
    if (
      method === "POST" &&
      pathname.startsWith("/api/migrations/9/") &&
      action in statuses
    ) {
      actions.push(action);
      if (nextError) {
        const code = nextError;
        nextError = null;
        return route.fulfill({ status: 409, json: { error: { code } } });
      }
      snapshot = {
        ...snapshot,
        status: statuses[action],
        error: null,
        resume_at: null,
      };
      return route.fulfill({ json: snapshot });
    }
    throw new Error(`Unexpected request ${method} ${pathname}`);
  });
  return {
    actions,
    reads: () => reads,
    update(next: Partial<MigrationProgress>) {
      snapshot = { ...snapshot, ...next };
    },
    failNextAction(code: string) {
      nextError = code;
    },
    failNextRead() {
      nextReadError = true;
    },
  };
}

test("opens from dashboard and history, polls active progress, and restores after reload", async ({
  page,
}) => {
  await page.clock.install();
  await page.setViewportSize({ width: 360, height: 800 });
  const server = await mockProgress(page, {
    ...sample,
    status: "FETCHING",
    phase: "FETCHING",
    processed: 0,
    total: null,
    counts: {},
    current_track: null,
  });
  await page.goto("/");
  await page
    .getByRole("region", { name: "Активная задача" })
    .getByRole("link", { name: /Миграция №9/ })
    .click();
  await expect(page).toHaveURL(/#migration\/9$/);
  await expect(page.getByText("Общий объём уточняется.")).toBeVisible();
  await expect(page.getByRole("progressbar")).toHaveCount(0);
  server.update(sample);
  await page.clock.runFor(2000);
  await expect(page.getByText("Трек для проверки")).toBeVisible();
  await expect(page.getByText("Исполнитель")).toBeVisible();
  await expect(page.getByText("Обработано 5 из 8")).toBeVisible();
  await expect(page.getByRole("progressbar")).toHaveAttribute("value", "62");
  await expect(page.getByRole("term")).toHaveText([
    "Точные совпадения",
    "Спорные совпадения",
    "Не найдено",
    "Ошибки",
  ]);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(
    360,
  );

  server.update({
    status: "AWAITING_REVIEW",
    processed: 8,
    current_track: null,
  });
  await page.clock.runFor(2100);
  await expect(page.getByText("Нужна проверка")).toBeVisible();
  const stopped = server.reads();
  await page.clock.runFor(6500);
  expect(server.reads()).toBe(stopped);
  await expect(
    page.getByRole("button", { name: "Повторить ошибки" }),
  ).toBeVisible();

  await page.reload();
  await expect(page.getByRole("progressbar")).toHaveAttribute("value", "100");
  await page.getByRole("link", { name: "История", exact: true }).click();
  await page.getByRole("link", { name: /Миграция №9/ }).click();
  await expect(
    page.getByRole("heading", { name: "Миграция №9" }),
  ).toBeVisible();
});

test("handles waiting, pause, resume, retry, and confirms cancellation", async ({
  page,
}) => {
  const time = new Date("2026-12-10T10:00:00Z");
  const resumeAt = new Date(time.getTime() + 30_000).toISOString();
  await page.clock.install({ time });
  const server = await mockProgress(page, {
    ...sample,
    status: "WAITING_RATE_LIMIT",
    error: "spotify_rate_limited",
    resume_at: resumeAt,
  });
  await page.goto("/#migration/9");
  const resume = page.getByRole("button", { name: "Продолжить" });
  await expect(resume).toBeDisabled();
  await expect(
    page.getByText("Spotify ограничил частоту запросов."),
  ).toBeVisible();
  await expect(page.locator("time")).toHaveAttribute("datetime", resumeAt);
  await page.clock.fastForward(31_000);
  await expect(resume).toBeEnabled();
  await resume.click();
  await expect(page.getByRole("button", { name: "Продолжить" })).toHaveCount(0);

  await page.getByRole("button", { name: "Приостановить" }).click();
  await expect(page.getByText("На паузе")).toBeVisible();
  await page.reload();
  await expect(page.getByText("На паузе")).toBeVisible();
  await resume.click();
  await expect(
    page.getByRole("button", { name: "Приостановить" }),
  ).toBeVisible();

  server.update({ status: "FAILED", error: "spotify_timeout" });
  await page.clock.runFor(2200);
  await expect(page.getByText("Spotify не ответил вовремя.")).toBeVisible();
  const retry = page.getByRole("button", { name: "Повторить ошибки" });
  server.failNextAction("migration_already_active");
  await retry.click();
  await expect(page.getByRole("alert")).toContainText(
    "Уже есть активная миграция",
  );
  await retry.click();
  await expect(
    page.getByRole("button", { name: "Приостановить" }),
  ).toBeVisible();

  await page.getByRole("button", { name: "Отменить миграцию" }).click();
  await expect(
    page.getByText(/Уже добавленная музыка останется/),
  ).toBeVisible();
  await page.getByRole("button", { name: "Назад" }).click();
  expect(server.actions).not.toContain("cancel");
  await page.getByRole("button", { name: "Отменить миграцию" }).click();
  await page.getByRole("button", { name: "Подтвердить отмену" }).click();
  await expect(page.getByText("Отменена")).toBeVisible();
  await expect(page.getByText("Нет доступных действий.")).toBeVisible();
  expect(server.actions).toEqual([
    "resume",
    "pause",
    "resume",
    "retry",
    "retry",
    "cancel",
  ]);
});

test("keeps the last snapshot on a failed poll and shows import counts after recovery", async ({
  page,
}) => {
  await page.clock.install();
  const server = await mockProgress(page);
  await page.goto("/#migration/9");
  await expect(page.getByText("Обработано 5 из 8")).toBeVisible();
  server.failNextRead();
  await page.clock.runFor(2100);
  await expect(page.getByRole("alert")).toBeVisible();
  await expect(page.getByText("Обработано 5 из 8")).toBeVisible();

  server.update({
    status: "WAITING_QUOTA",
    phase: "IMPORTING",
    error: "spotify_quota_exceeded",
    resume_at: null,
    current_track: null,
    processed: 5,
    total: 7,
    import_counts: {
      added: 3,
      already_present: 1,
      skipped: 0,
      not_found: 0,
      errors: 1,
      pending: 2,
    },
  });
  await page.clock.runFor(2100);
  await expect(page.getByText("Обработано 5 из 7")).toBeVisible();
  await expect(
    page.getByRole("heading", { name: "Результаты импорта" }),
  ).toBeVisible();
  await expect(page.getByText(/Квота Spotify исчерпана/)).toBeVisible();
  await expect(page.locator("time")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Продолжить" })).toBeEnabled();
  await expect(page.getByRole("alert")).toHaveCount(0);
  expect(server.actions).toEqual([]);
});

test("separates historical estimates and measured search attempts on mobile", async ({
  page,
}) => {
  await page.setViewportSize({ width: 360, height: 800 });
  const server = await mockProgress(page, {
    ...sample,
    spotify_usage: {
      total: 12,
      historical_estimate: 45,
      operations: {
        search: 7,
        manual: 1,
        library: 1,
        verify: 1,
        write: 2,
        oauth: 0,
      },
      retries: 1,
      after_refresh: 0,
      rate_limited: 1,
      quota_exceeded: 0,
      cache_hits: 0,
      positions: 10,
      unique_tracks: 8,
      processed_tracks: 5,
      searched_tracks: 4,
      searches_per_track: 1.75,
      distribution: { "1": 3, "4": 1 },
    },
  });
  await page.goto("/#migration/9");
  await expect(page.getByText(/примерно 45 поисковых/)).toBeVisible();
  await expect(page.getByText("1,75", { exact: true })).toBeVisible();
  await expect(page.getByRole("row", { name: "1 3" })).toBeVisible();
  await page.getByText("Операции и повторы").click();
  await expect(page.getByText("Ограничения частоты")).toBeVisible();
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(360);
  await page.reload();
  await expect(page.getByText("1,75", { exact: true })).toBeVisible();
  expect(server.actions).toEqual([]);
});

test("persists quota scheduling without submitting resume or import", async ({
  page,
}) => {
  const server = await mockProgress(page, {
    ...sample,
    status: "WAITING_QUOTA",
    error: "spotify_quota_exceeded",
    resume_at: "2099-12-17T18:14:04Z",
  });
  await page.goto("/#migration/9");
  const checkbox = page.getByRole("checkbox", {
    name: /Автоматически продолжать/,
  });
  await expect(checkbox).not.toBeChecked();
  await checkbox.check();
  await expect(page.getByText(/Вкладку можно закрыть/)).toBeVisible();
  await page.reload();
  await expect(checkbox).toBeChecked();
  await expect(page.getByText(/Автоматическая попытка/)).toBeVisible();
  await checkbox.uncheck();
  await expect(page.getByText(/После ожидания продолжи вручную/)).toBeVisible();
  server.update({ quota_auto_resume: true, auto_resume_pending: false });
  await page.reload();
  await expect(page.getByText(/Повторная попытка/)).toBeVisible();
  server.update({ resume_at: null });
  await page.reload();
  await expect(page.getByText(/не указал время/)).toBeVisible();
  expect(server.actions).toEqual([]);
});

test("switches legacy search explicitly and shows deferred progress", async ({
  page,
}) => {
  const server = await mockProgress(page, {
    ...sample,
    status: "PAUSED",
    search: null,
  });
  await page.goto("/#migration/9");
  await page.getByRole("button", { name: "Перейти на два прохода" }).click();
  await expect(page.getByText(/Проход 1 из 2/)).toBeVisible();
  server.update({
    search: {
      pass_number: 2,
      extended_remaining: 3,
      deferred: true,
      exhausted: 1,
    },
  });
  await page.reload();
  await expect(page.getByText(/Расширенный поиск на паузе/)).toBeVisible();
  await expect(
    page.getByText(/Исчерпали лимит попыток из-за ошибок 1/),
  ).toBeVisible();
});

test("shows the first differing playlist occurrence before retry", async ({
  page,
}) => {
  await mockProgress(page, {
    ...sample,
    phase: "IMPORTING",
    status: "FAILED",
    error: "spotify_playlist_content_conflict",
    staged_revision: 2,
    playlist_conflict: {
      name: "Копия",
      target_id: "A".repeat(22),
      expected_count: 2,
      actual_count: 3,
      position: 2,
      expected: "spotify:track:C",
      actual: "spotify:track:X",
    },
  });
  await page.goto("/#migration/9");
  const diff = page
    .getByRole("alert")
    .filter({ hasText: "Первое расхождение" });
  await expect(diff).toContainText("на позиции 2");
  await expect(diff).toContainText("spotify:track:C");
  await expect(diff).toContainText("spotify:track:X");
  await expect(diff.getByRole("link")).toHaveAttribute(
    "href",
    "https://open.spotify.com/playlist/" + "A".repeat(22),
  );
});
