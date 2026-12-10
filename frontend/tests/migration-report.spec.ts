import { readFile } from "node:fs/promises";
import { expect, test, type Page } from "@playwright/test";
import type { Connection } from "../src/api";
import type { MigrationReport } from "../src/report-api";

const playlist = "https://open.spotify.com/playlist/" + "P".repeat(22);
const accounts: Connection[] = [
  {
    id: 1,
    provider: "yandex",
    display_name: "Тестовый Яндекс",
    external_user_id: "yandex-test",
  },
  {
    id: 2,
    provider: "spotify",
    display_name: "Тестовый Spotify",
    external_user_id: "spotify-test",
  },
  {
    id: 3,
    provider: "yandex",
    display_name: "Другой аккаунт",
    external_user_id: "yandex-other",
  },
];
const full: MigrationReport = {
  status: "COMPLETED",
  completed_at: "2026-12-10T10:00:00Z",
  error: null,
  unique_source_tracks: 5,
  source_positions: 7,
  destination_positions: 8,
  counts: {
    added: 6,
    already_present: 2,
    skipped: 0,
    not_found: 0,
    errors: 0,
    pending: 0,
  },
  destinations: [],
};
full.destinations = [
  {
    playlist_id: 1,
    kind: "private_playlist",
    name: "Созданный плейлист",
    playlist_url: playlist,
    total_positions: 8,
    counts: full.counts,
  },
];
const partial: MigrationReport = {
  ...full,
  counts: {
    added: 3,
    already_present: 1,
    skipped: 1,
    not_found: 2,
    errors: 1,
    pending: 0,
  },
};
const cancelled: MigrationReport = {
  ...partial,
  status: "CANCELLED",
  completed_at: null,
  counts: { ...partial.counts, skipped: 3, errors: 0 },
};
const failed: MigrationReport = {
  ...full,
  status: "FAILED",
  completed_at: null,
  error: "spotify_timeout",
  counts: {
    ...full.counts,
    added: 0,
    already_present: 0,
    errors: 1,
    pending: 7,
  },
  destinations: [],
};

async function mockReports(page: Page) {
  let connected = [...accounts];
  const reports = new Map<number, MigrationReport>([
    [9, full],
    [10, partial],
    [11, cancelled],
    [12, failed],
  ]);
  const linked = [9, 10, 11];
  const calls: {
    method: string;
    path: string;
    connectionId: string | null;
    format: string | null;
  }[] = [];
  let failDownload = false;
  let failDisconnect = false;
  await page.route("**/api/**", async (route) => {
    const { pathname, searchParams } = new URL(route.request().url());
    const method = route.request().method();
    const connectionId = searchParams.get("connection_id");
    const format = searchParams.get("format");
    calls.push({ method, path: pathname, connectionId, format });
    if (method === "GET" && pathname === "/api/connections") {
      return route.fulfill({ json: connected });
    }
    if (method === "GET" && pathname === "/api/migrations") {
      const offset = Number(searchParams.get("offset"));
      const limit = Number(searchParams.get("limit"));
      const items = [...reports.entries()].map(([id, report]) => ({
        id,
        status: report.status,
        created_at: "2026-12-09T10:00:00Z",
        completed_at: report.completed_at,
      }));
      return route.fulfill({
        json: {
          offset,
          limit,
          total: items.length,
          active: null,
          items: items.slice(offset, offset + limit),
        },
      });
    }
    if (method === "GET" && pathname === "/api/data") {
      const migrations = !connectionId
        ? reports.size
        : connectionId === "1"
          ? linked.filter((id) => reports.has(id)).length
          : 0;
      return route.fulfill({
        json: { connections: connectionId ? 1 : connected.length, migrations },
      });
    }
    if (method === "DELETE" && pathname.startsWith("/api/connections/")) {
      if (failDisconnect) {
        failDisconnect = false;
        return route.fulfill({
          status: 503,
          json: { error: { code: "migration_schema_unavailable" } },
        });
      }
      connected = connected.filter(
        ({ id }) => id !== Number(pathname.split("/").at(-1)),
      );
      if (pathname.endsWith("/1")) linked.forEach((id) => reports.delete(id));
      return route.fulfill({ status: 204 });
    }
    if (method === "DELETE" && pathname === "/api/data") {
      connected = [];
      reports.clear();
      return route.fulfill({ status: 204 });
    }
    const migration = /^\/api\/migrations\/(\d+)(.*)$/.exec(pathname);
    if (migration) {
      const id = Number(migration[1]);
      const action = migration[2];
      const report = reports.get(id);
      if (!report)
        return route.fulfill({
          status: 404,
          json: { error: { code: "migration_not_found" } },
        });
      if (method === "GET" && action === "/progress")
        return route.fulfill({
          json: {
            id,
            status: report.status,
            phase: "IMPORTING",
            total: 8,
            processed: 6,
            counts: {},
            import_counts: report.counts,
            current_track: null,
            error: report.error,
            resume_at: null,
          },
        });
      if (method === "GET" && action === "/report")
        return route.fulfill({ json: report });
      if (method === "GET" && action === "/report/export") {
        if (failDownload) {
          failDownload = false;
          return route.fulfill({
            status: 404,
            json: { error: { code: "migration_not_found" } },
          });
        }
        const headers = {
          "Content-Disposition": `attachment; filename="migration-${id}.${format}"`,
        };
        if (format === "csv")
          return route.fulfill({
            headers,
            contentType: "text/csv",
            body: "scope,migration_id,added\nmigration,9,6\n",
          });
        return route.fulfill({
          headers,
          json: { migration_id: id, counts: report.counts },
        });
      }
      if (method === "DELETE" && action === "") {
        reports.delete(id);
        return route.fulfill({ status: 204 });
      }
    }
    throw new Error(`Unexpected request ${method} ${pathname}`);
  });
  return {
    calls,
    deletes: () =>
      calls.filter(({ method }) => method === "DELETE").map(({ path }) => path),
    rejectDownload() {
      failDownload = true;
    },
    rejectDisconnect() {
      failDisconnect = true;
    },
  };
}

test("opens finished reports from history and progress and distinguishes actual outcomes", async ({
  page,
}) => {
  await mockReports(page);
  await page.goto("/#history");
  await page.getByRole("link", { name: /Миграция №9/ }).click();
  await expect(
    page.getByRole("heading", { name: "Перенос завершён" }),
  ).toBeVisible();
  await expect(page.getByRole("term").allTextContents()).resolves.toContain(
    "Уникальные исходные треки",
  );
  await expect(page.getByRole("term").allTextContents()).resolves.toContain(
    "Позиции по назначениям",
  );
  const playlistLink = page.getByRole("link", { name: "Созданный плейлист" });
  await expect(playlistLink).toHaveAttribute("href", playlist);
  await expect(playlistLink).toHaveAttribute("target", "_blank");
  await page.context().route("https://open.spotify.com/**", (route) =>
    route.fulfill({
      contentType: "text/html; charset=utf-8",
      body: '<h1 data-testid="mock-playlist">Mock playlist</h1>',
    }),
  );
  const popup = page.waitForEvent("popup");
  await playlistLink.click();
  const external = await popup;
  await expect(external).toHaveURL(playlist);
  await expect(external.getByTestId("mock-playlist")).toBeVisible();
  await external.close();
  await page.setViewportSize({ width: 360, height: 800 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(
    360,
  );

  await page.getByRole("link", { name: "К истории" }).click();
  await page.getByRole("link", { name: /Миграция №10/ }).click();
  await expect(
    page.getByRole("heading", { name: "Перенос выполнен частично" }),
  ).toBeVisible();
  await page.goto("/#migration/11");
  await page.getByRole("link", { name: "Открыть итоги" }).click();
  await expect(
    page.getByRole("heading", { name: "Миграция отменена" }),
  ).toBeVisible();
  await page.goto("/#migration/12/report");
  await expect(
    page.getByRole("heading", { name: "Миграция остановилась с ошибкой" }),
  ).toBeVisible();
});

test("downloads the server exports and leaves the report open if a download fails", async ({
  page,
}) => {
  const mock = await mockReports(page);
  await page.goto("/#migration/9/report");
  mock.rejectDownload();
  await page.getByRole("button", { name: "Скачать CSV" }).click();
  await expect(page.getByRole("alert")).toContainText("Миграция не найдена.");
  await expect(
    page.getByRole("heading", { name: "Итоги миграции №9" }),
  ).toBeVisible();

  const csvEvent = page.waitForEvent("download");
  await page.getByRole("button", { name: "Скачать CSV" }).click();
  const csv = await csvEvent;
  expect(csv.suggestedFilename()).toBe("migration-9.csv");
  expect(await readFile(await csv.path(), "utf8")).toContain("migration,9,6");

  const jsonEvent = page.waitForEvent("download");
  await page.getByRole("button", { name: "Скачать JSON" }).click();
  const json = await jsonEvent;
  expect(json.suggestedFilename()).toBe("migration-9.json");
  expect(JSON.parse(await readFile(await json.path(), "utf8"))).toEqual({
    migration_id: 9,
    counts: full.counts,
  });
  expect(mock.deletes()).toEqual([]);
});

test("deletes only the confirmed history entry and goes back to the refreshed list", async ({
  page,
}) => {
  const mock = await mockReports(page);
  await page.goto("/#migration/9/report");
  const action = page.getByRole("button", { name: "Удалить запись истории" });
  const dialog = page.getByRole("dialog", { name: "Удалить запись истории" });
  await action.click();
  await expect(
    dialog.getByText(/миграция №9.*Исходных позиций в отчёте: 7/),
  ).toBeVisible();
  await dialog.getByRole("button", { name: "Назад" }).click();
  expect(mock.deletes()).toEqual([]);
  await action.click();
  await dialog.getByRole("button", { name: "Подтвердить удаление" }).click();
  await expect(page).toHaveURL(/#history$/);
  await expect(page.getByRole("link", { name: /Миграция №10/ })).toBeVisible();
  await expect(page.getByRole("link", { name: /Миграция №9/ })).toHaveCount(0);
  expect(mock.deletes()).toEqual(["/api/migrations/9"]);
});

test("shows the account and impacted data, and refreshes both connections and history after disconnection", async ({
  page,
}) => {
  const mock = await mockReports(page);
  await page.goto("/");
  const action = page.getByRole("button", {
    name: "Отключить Тестовый Яндекс",
  });
  const dialog = page.getByRole("dialog", { name: "Отключить аккаунт" });
  await action.click();
  await expect(
    dialog.getByText("Тестовый Яндекс", { exact: true }),
  ).toBeVisible();
  await expect(dialog.getByRole("definition").nth(0)).toHaveText("1");
  await expect(dialog.getByRole("definition").nth(1)).toHaveText("3");
  await dialog.getByRole("button", { name: "Назад" }).click();
  expect(mock.deletes()).toEqual([]);

  mock.rejectDisconnect();
  await action.click();
  await dialog.getByRole("button", { name: "Подтвердить отключение" }).click();
  await expect(dialog.getByRole("alert")).toContainText(
    "обнови локальную базу",
  );
  await dialog.getByRole("button", { name: "Подтвердить отключение" }).click();
  await expect(
    page
      .getByRole("status")
      .filter({ hasText: "Аккаунт «Тестовый Яндекс» отключён." }),
  ).toBeVisible();
  await expect(action).toHaveCount(0);
  await expect(
    page.getByText("Тестовый Spotify", { exact: true }),
  ).toBeVisible();
  await expect(page.getByRole("link", { name: /Миграция №9/ })).toHaveCount(0);
  await expect(page.getByRole("link", { name: /Миграция №12/ })).toBeVisible();
  expect(mock.deletes()).toEqual(["/api/connections/1", "/api/connections/1"]);
});

test("clears all local data only after confirming the read-only scope", async ({
  page,
}) => {
  const mock = await mockReports(page);
  await page.goto("/");
  const action = page.getByRole("button", {
    name: "Очистить локальные данные",
  });
  const dialog = page.getByRole("dialog", {
    name: "Очистить локальные данные",
  });
  await action.click();
  await expect(dialog.getByRole("definition").nth(0)).toHaveText("3");
  await expect(dialog.getByRole("definition").nth(1)).toHaveText("4");
  await expect(
    dialog.getByText("Треки и плейлисты в музыкальных сервисах сохранятся."),
  ).toBeVisible();
  await dialog.getByRole("button", { name: "Закрыть" }).click();
  expect(mock.deletes()).toEqual([]);
  await action.click();
  await dialog.getByRole("button", { name: "Подтвердить удаление" }).click();
  await expect(
    page.getByRole("status").filter({ hasText: "Локальные данные удалены." }),
  ).toBeVisible();
  await expect(page.getByText("Миграций пока нет")).toBeVisible();
  await expect(page.getByText("Нет подключения", { exact: true })).toHaveCount(
    2,
  );
  expect(mock.deletes()).toEqual(["/api/data"]);
  expect(
    mock.calls.some(
      ({ path, method, connectionId }) =>
        method === "GET" && path === "/api/data" && connectionId === null,
    ),
  ).toBeTruthy();
});
