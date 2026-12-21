import { expect, test, type Page } from "@playwright/test";

const accounts = [
  {
    id: 1,
    provider: "yandex",
    display_name: "Анна Яндекс",
    external_user_id: "yandex-1",
  },
  {
    id: 2,
    provider: "spotify",
    display_name: "Анна Spotify",
    external_user_id: "spotify-2",
  },
  {
    id: 3,
    provider: "yandex",
    display_name: "Другой аккаунт",
    external_user_id: "yandex-3",
  },
];
const collections = [
  {
    id: "liked_tracks",
    kind: "liked_tracks",
    title: "Мне нравится",
    track_count: null,
  },
  { id: "7", kind: "playlist", title: "Утренний плейлист", track_count: 12 },
  { id: "8", kind: "playlist", title: "Вечерний плейлист", track_count: 20 },
];
const entry = {
  id: 9,
  status: "MATCHING",
  created_at: "2026-12-10T10:00:00Z",
  completed_at: null,
};
const past = { ...entry, id: 11, status: "COMPLETED" };

async function mockApi(page: Page, initialAccounts = accounts) {
  let available = initialAccounts;
  let startFails = true;
  const calls: { path: string; method: string; body: unknown }[] = [];
  await page.route("**/api/**", async (route) => {
    const { pathname, searchParams } = new URL(route.request().url());
    const method = route.request().method();
    const body = route.request().postDataJSON() as unknown;
    calls.push({ path: pathname, method, body });
    if (pathname.startsWith("/api/match-cache/"))
      return route.fulfill({
        json: { eligible: 8, conflicts: 2, token: "preview" },
      });
    if (pathname === "/api/connections")
      return route.fulfill({ json: available });
    if (pathname === "/api/connections/yandex" && method === "POST") {
      if ((body as { token: string }).token === "bad") {
        return route.fulfill({
          status: 401,
          json: { error: { code: "yandex_invalid_token" } },
        });
      }
      available = [...available, accounts[0]];
      return route.fulfill({ json: accounts[0] });
    }
    if (pathname === "/api/migrations/like-copies")
      return route.fulfill({
        json: [
          {
            id: 7,
            migration_id: 11,
            name: "Мне нравится",
            target_id: "A".repeat(22),
          },
        ],
      });
    if (pathname === "/api/migrations" && method === "GET") {
      const offset = Number(searchParams.get("offset"));
      return route.fulfill({
        json: {
          offset,
          total: 11,
          active: entry,
          items: offset ? [entry] : [past],
        },
      });
    }
    if (pathname.endsWith("/collections")) {
      return route.fulfill({
        json: pathname.includes("/3/")
          ? [{ ...collections[1], id: "10", title: "Другой плейлист" }]
          : collections,
      });
    }
    if (pathname === "/api/migrations" && method === "POST")
      return route.fulfill({ status: 201, json: { id: 12 } });
    if (pathname === "/api/migrations/12/progress" && method === "GET") {
      return route.fulfill({
        json: {
          id: 12,
          status: "FETCHING",
          phase: "FETCHING",
          total: null,
          processed: 0,
          counts: {},
          import_counts: null,
          current_track: null,
          error: null,
          resume_at: null,
        },
      });
    }
    if (pathname === "/api/migrations/12/start" && method === "POST") {
      if (startFails) {
        startFails = false;
        return route.fulfill({
          status: 409,
          json: { error: { code: "migration_already_active" } },
        });
      }
      return route.fulfill({ status: 202, json: { id: 12 } });
    }
    throw new Error(`Unexpected request ${method} ${pathname}`);
  });
  return calls;
}

test("shows accounts, the active migration outside the first page, and responsive themes", async ({
  page,
}) => {
  await mockApi(page);
  await page.goto("/");
  await expect(
    page.getByRole("heading", { name: "Перенос медиатеки" }),
  ).toBeVisible();
  await expect(page.getByText("Анна Spotify")).toBeVisible();
  await expect(
    page
      .getByRole("region", { name: "Активная задача" })
      .getByText("Миграция №9"),
  ).toBeVisible();
  const history = page.getByRole("region", { name: "История миграций" });
  await expect(history.getByText("Миграция №11")).toBeVisible();
  await history.getByRole("button", { name: "Следующая страница" }).click();
  await expect(history.getByText("Миграция №9")).toBeVisible();
  await expect(history.getByText("Миграция №11")).toHaveCount(0);

  await page.getByRole("button", { name: "Включить тёмную тему" }).click();
  await page.reload();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
  await page.setViewportSize({ width: 360, height: 800 });
  await expect(
    page.getByRole("heading", { name: "Перенос медиатеки" }),
  ).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(
    360,
  );
});

test("connects Yandex with a password field and displays authorization feedback", async ({
  page,
}) => {
  const calls = await mockApi(page, [accounts[1]]);
  await page.goto("/?spotify=connected");
  await expect(
    page.getByRole("status").filter({ hasText: "Spotify подключён." }),
  ).toBeVisible();
  await page.getByRole("button", { name: "Подключить Яндекс Музыку" }).click();
  await expect(
    page.getByRole("link", { name: "Как получить токен" }),
  ).toHaveAttribute("href", "https://ym.marshal.dev/token/");
  const token = page.getByLabel("OAuth-токен");
  await expect(token).toHaveAttribute("type", "password");
  await token.fill("bad");
  await page.getByRole("button", { name: "Подключить", exact: true }).click();
  await expect(page.getByRole("alert")).toContainText("недействителен");
  await token.fill(" mock-token ");
  await page.getByRole("button", { name: "Подключить", exact: true }).click();
  await expect(page.getByText("Анна Яндекс")).toBeVisible();
  await expect(token).toHaveCount(0);
  expect(
    calls
      .filter((call) => call.path === "/api/connections/yandex")
      .map((call) => call.body),
  ).toEqual([{ token: "bad" }, { token: "mock-token" }]);
  expect(await page.evaluate(() => JSON.stringify(localStorage))).not.toContain(
    "mock-token",
  );
  await expect(
    page.getByRole("link", { name: "Подключить другой аккаунт" }),
  ).toHaveAttribute("href", /\/api\/auth\/spotify\?return_to=dashboard$/);
});

test("previews one, many or all playlists and retries a saved draft without writes", async ({
  page,
}) => {
  const calls = await mockApi(page);
  await page.goto("/#new");
  await expect(
    page.getByRole("heading", { name: "Новая миграция" }),
  ).toBeVisible();
  const button = page.getByRole("button", { name: "Запустить поиск" });
  await expect(button).toBeDisabled();
  const autoResume = page.getByRole("checkbox", {
    name: /Автоматически продолжать/,
  });
  await expect(autoResume).not.toBeChecked();
  await autoResume.check();
  await page.getByLabel("Сделать паузу перед расширенным поиском").check();
  await page.getByRole("checkbox", { name: /Утренний плейлист/ }).check();
  await expect(page.getByText("Плейлистов: 1")).toBeVisible();
  await page.getByRole("checkbox", { name: /Вечерний плейлист/ }).check();
  await expect(page.getByText("Плейлистов: 2")).toBeVisible();
  await page.getByRole("radio", { name: "Все плейлисты" }).check();
  await page.getByRole("checkbox", { name: "Мне нравится" }).check();
  await page
    .getByRole("checkbox", {
      name: "Добавить лайки в приватный плейлист",
    })
    .check();
  await expect(
    page.getByText("В Liked Songs и приватный плейлист"),
  ).toBeVisible();
  expect(calls.filter((call) => call.method === "POST")).toHaveLength(0);
  await button.click();
  await expect(page.getByText("Черновик №12 сохранён.")).toBeVisible();
  await page.getByRole("button", { name: "Повторить запуск" }).click();
  await expect(
    page.getByRole("heading", { name: "Миграция №12" }),
  ).toBeVisible();
  await expect(page).toHaveURL(/#migration\/12$/);
  await expect(page.getByText("Общий объём уточняется.")).toBeVisible();
  const actions = calls.filter((call) => call.method === "POST");
  expect(actions).toEqual([
    {
      path: "/api/migrations",
      method: "POST",
      body: {
        source_connection_id: 1,
        target_connection_id: 2,
        include_likes: true,
        copy_likes_to_playlist: true,
        quota_auto_resume: true,
        defer_extended: true,
        all_playlists: true,
        playlist_ids: [],
      },
    },
    { path: "/api/migrations/12/start", method: "POST", body: null },
    { path: "/api/migrations/12/start", method: "POST", body: null },
  ]);
});

test("clears the selection when changing Yandex accounts and previews selected playlists on mobile", async ({
  page,
}) => {
  await mockApi(page);
  await page.setViewportSize({ width: 360, height: 800 });
  await page.goto("/#new");
  await page.getByRole("checkbox", { name: /Вечерний плейлист/ }).check();
  await page.getByLabel("Яндекс Музыка").selectOption("3");
  await expect(
    page.getByRole("checkbox", { name: /Вечерний плейлист/ }),
  ).toHaveCount(0);
  await expect(
    page.getByRole("button", { name: "Запустить поиск" }),
  ).toBeDisabled();
  await page.getByRole("checkbox", { name: /Другой плейлист/ }).check();
  await expect(page.getByText("Плейлистов: 1")).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(
    360,
  );
});

test("guides a user without both accounts back to connections", async ({
  page,
}) => {
  await mockApi(page, []);
  await page.goto("/#new");
  await expect(
    page.getByRole("heading", { name: "Подключи оба аккаунта" }),
  ).toBeVisible();
  await page.getByRole("link", { name: "К подключениям" }).click();
  await expect(
    page.getByRole("heading", { name: "Подключения" }),
  ).toBeVisible();
});

test("previews history before applying and separates market contexts", async ({
  page,
}) => {
  const calls = await mockApi(page);
  await page.goto("/#new");
  const market = page.getByLabel(/Страна аккаунта Spotify/);
  await market.fill("de");
  await page.getByText("Заполнить кеш из истории").click();
  await page.getByRole("button", { name: "Проверить историю" }).click();
  await expect(
    page.getByText(/Пригодных совпадений — 8. Конфликтов — 2/),
  ).toBeVisible();
  expect(calls.some((call) => call.path.endsWith("/apply"))).toBeFalsy();
  await page.getByRole("button", { name: "Сохранить в кеш" }).click();
  await expect(page.getByText(/Сохранено совпадений — 8/)).toBeVisible();
  expect(calls.find((call) => call.path.endsWith("/apply"))?.body).toEqual({
    source_connection_id: 1,
    target_connection_id: 2,
    market: "DE",
    token: "preview",
  });
  await market.fill("FR");
  await expect(page.getByText(/Сохранено совпадений/)).toHaveCount(0);
});

test("restoring removed likes and reusing a private copy require explicit choices", async ({
  page,
}) => {
  const calls = await mockApi(page);
  await page.goto("/#new");
  await page.getByRole("checkbox", { name: "Мне нравится" }).check();
  const restore = page.getByRole("checkbox", {
    name: /Восстановить в Spotify/,
  });
  await expect(restore).not.toBeChecked();
  await page
    .getByRole("checkbox", { name: /Добавить лайки в приватный/ })
    .check();
  const copy = page.getByLabel("Назначение для копии");
  await expect(copy).toHaveValue("");
  await copy.selectOption("7");
  await restore.check();
  await page.getByRole("button", { name: "Запустить поиск" }).click();
  await expect(page.getByText("Черновик №12 сохранён.")).toBeVisible();
  expect(
    calls.find((c) => c.method === "POST" && c.path === "/api/migrations")
      ?.body,
  ).toMatchObject({ restore_removed_likes: true, reuse_likes_playlist_id: 7 });
});
