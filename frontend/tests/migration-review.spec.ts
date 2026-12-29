import { expect, test, type Page } from "@playwright/test";
import type { ImportPreview, MatchDetail, Candidate } from "../src/review-api";

const target = "A".repeat(22);
const linked = "Z".repeat(22);
const baseCandidate: Candidate = {
  id: target,
  name: "Концертная запись",
  artists: ["Ёлка"],
  album: "Концертный альбом",
  duration_ms: 187_000,
  external_ids_isrc: "USAAA0600002",
  versions: ["live"],
  url: `https://open.spotify.com/track/${target}`,
  cover_url: "https://i.scdn.co/image/test",
  score: 88,
  is_playable: true,
  reasons: ["duration_conflict"],
  criteria: [{ name: "duration", score: 35, effective_weight: 15 }],
};
const first: MatchDetail = {
  id: 101,
  migration_id: 9,
  track: {
    id: 1,
    source_id: "1",
    title: "Спорный трек",
    artists: ["Ёлка"],
    album: "Первый альбом",
    duration_ms: 180_000,
    version: "Live 2012",
    explicit: true,
    isrc: "USAAA0600001",
    source_url: "https://music.yandex.ru/track/1",
    cover_url: "https://avatars.yandex.net/test",
  },
  status: "REVIEW_REQUIRED",
  confidence: 88,
  target_track_id: null,
  candidates: [
    baseCandidate,
    ...["B", "C", "D", "E", "F"].map((char) => ({
      ...baseCandidate,
      id: char.repeat(22),
      name: `Вариант ${char}`,
      url: null,
      is_playable: char !== "B",
    })),
  ],
  reasons: ["ambiguous_candidates"],
  manually_selected: false,
  error: null,
};
const second: MatchDetail = {
  ...first,
  id: 102,
  track: {
    ...first.track,
    id: 2,
    source_id: "2",
    title: "Трек без совпадения",
    artists: ["Другой артист"],
    source_url: undefined,
    cover_url: undefined,
  },
  confidence: null,
  candidates: [],
  status: "NOT_FOUND",
};
const resolved: MatchDetail = {
  ...first,
  id: 103,
  track: {
    ...first.track,
    id: 3,
    source_id: "3",
    title: "Готовый трек",
    artists: ["Другой артист"],
  },
  status: "MATCHED",
  target_track_id: target,
  confidence: 99,
};
const reviewUrl = "/#migration/9/review";
const tokens = { stale: "a".repeat(64), fresh: "b".repeat(64) };

async function mockReview(
  page: Page,
  padded = false,
  offline = false,
  staged = false,
) {
  const rows = new Map<number, MatchDetail>(
    [first, second, resolved].map((row) => [row.id, structuredClone(row)]),
  );
  if (padded) {
    for (let id = 4; id < 30; id += 1) {
      rows.set(100 + id, {
        ...second,
        id: 100 + id,
        track: {
          ...second.track,
          id,
          source_id: String(id),
          title: `Позиция ${id}`,
          artists: ["Каталог"],
        },
      });
    }
  }
  let phase = offline ? "WAITING_QUOTA" : "AWAITING_REVIEW";
  if (offline) for (const row of rows.values()) row.version = 0;
  let stale = !staged;
  let partialSearch = false;
  const calls: {
    method: string;
    path: string;
    body: unknown;
    params: URLSearchParams;
  }[] = [];
  function preview(): ImportPreview {
    const blocked = [...rows.values()].some(
      (row) => row.status === "REVIEW_REQUIRED",
    );
    return {
      target_connection_id: 2,
      preview_token: stale ? tokens.stale : tokens.fresh,
      confirmed: phase === "IMPORTING",
      can_confirm: !blocked && phase !== "IMPORTING",
      blockers: blocked ? ["review_required"] : [],
      total_positions: 8,
      ready_positions: stale ? 3 : 4,
      destination_items: stale ? 5 : 6,
      excluded: blocked
        ? { REVIEW_REQUIRED: 1, NOT_FOUND: 2 }
        : { SKIPPED: 1, NOT_FOUND: 2 },
      collections: [
        {
          playlist_id: 1,
          name: "Мне нравится",
          total_positions: 8,
          ready_positions: stale ? 3 : 4,
          destinations: [
            { kind: "liked_songs", name: "Liked Songs", item_count: 2 },
            {
              kind: "private_playlist",
              name: "Копия лайков",
              item_count: stale ? 3 : 4,
            },
          ],
        },
      ],
    };
  }
  await page.route(
    /https:\/\/(?:i\.scdn\.co|avatars\.yandex\.net)\//,
    (route) =>
      route.fulfill({
        contentType: "image/png",
        body: Buffer.from(
          "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jf2YAAAAASUVORK5CYII=",
          "base64",
        ),
      }),
  );
  await page.route("**/api/**", async (route) => {
    const { pathname, searchParams } = new URL(route.request().url());
    const method = route.request().method();
    const body = route.request().postDataJSON() as unknown;
    calls.push({ method, path: pathname, body, params: searchParams });
    if (method === "GET" && pathname === "/api/connections") {
      return route.fulfill({
        json: [
          {
            id: 2,
            provider: "spotify",
            display_name: "Тестовый аккаунт",
            external_user_id: "mock-spotify",
          },
        ],
      });
    }
    if (method === "GET" && pathname === "/api/migrations/9/progress") {
      return route.fulfill({
        json: {
          id: 9,
          status: phase,
          phase: phase === "IMPORTING" ? "IMPORTING" : "MATCHING",
          total: 3,
          processed: 3,
          counts: {},
          import_counts: null,
          current_track: null,
          error: null,
          resume_at: null,
        },
      });
    }
    if (method === "GET" && pathname === "/api/migrations/9/tracks") {
      if (searchParams.has("order_view")) {
        const pid = Number(searchParams.get("playlist_id"));
        const ordered =
          pid !== 1 || searchParams.get("copy_likes_to_playlist") === "true";
        const sequence =
          pid === 3
            ? []
            : pid === 4
              ? Array<number>(105).fill(103)
              : [103, 101, 103, 102];
        let count = 0;
        const positions = sequence.map((key, position) => {
          const match = rows.get(key)!;
          const ready = match.status === "MATCHED";
          return {
            position,
            track: match.track,
            match,
            occurrences: key === 103 ? 2 : 1,
            decision: ready ? "READY" : match.status,
            target_position: ready ? count++ : null,
          };
        });
        const items = positions
          .filter(
            (p) =>
              searchParams.get("order_view") !== "spotify" ||
              p.decision === "READY",
          )
          .filter(
            (p) =>
              searchParams.get("order_filter") !== "gaps" ||
              p.decision !== "READY",
          );
        const start = Number(searchParams.get("offset"));
        return route.fulfill({
          json: {
            total: items.length,
            source_total: sequence.length,
            ordered,
            destination_total: count,
            liked_total: pid === 1 ? 1 : null,
            items: items.slice(start, start + 50),
            affected: searchParams.has("changed_track_id")
              ? [
                  {
                    playlist_id: 2,
                    name: "Избранное",
                    count: 2,
                    positions: [0, 2],
                  },
                ]
              : [],
          },
        });
      }
      const filter = searchParams.get("status");
      const query = searchParams.get("q")?.toLocaleLowerCase("ru") ?? "";
      const after = Number(searchParams.get("after_track_id"));
      const offset = Number(searchParams.get("offset"));
      const limit = Number(searchParams.get("limit"));
      const order = searchParams.get("sort");
      const filtered = [...rows.values()].filter(
        (row) =>
          row.track.id > after &&
          (filter === "all" ||
            (filter === "attention"
              ? [
                  "REVIEW_REQUIRED",
                  "NOT_FOUND",
                  "UNAVAILABLE",
                  "ERROR",
                ].includes(row.status)
              : filter === row.status)) &&
          `${row.track.title} ${row.track.artists.join(" ")}`
            .toLocaleLowerCase("ru")
            .includes(query),
      );
      if (order === "score_desc")
        filtered.sort((a, b) => (b.confidence ?? -1) - (a.confidence ?? -1));
      if (order === "score_asc")
        filtered.sort((a, b) => (a.confidence ?? 101) - (b.confidence ?? 101));
      return route.fulfill({
        json: {
          order_playlists: [
            { id: 2, name: "Избранное", likes: false },
            { id: 1, name: "Мне нравится", likes: true },
            { id: 3, name: "Пустой", likes: false },
            { id: 4, name: "Длинный", likes: false },
          ],
          migration_status: phase,
          local_review: offline,
          staged_enabled: staged,
          resume_at: offline ? "2027-01-01T10:00:00Z" : null,
          limit,
          offset,
          total: filtered.length,
          items: filtered
            .slice(offset, offset + limit)
            .map((match) => ({ track: match.track, match })),
        },
      });
    }
    if (pathname.startsWith("/api/matches/")) {
      const match = rows.get(Number(pathname.split("/")[3]));
      if (!match) throw new Error(`Unknown match ${pathname}`);
      if (method === "DELETE" && pathname.endsWith("/cache"))
        return route.fulfill({ json: match });
      if (method === "GET") return route.fulfill({ json: match });
      if (method === "PATCH") {
        const decision = body as {
          action: string;
          candidate_id?: string;
          spotify_track?: string;
        };
        if (offline) {
          if ((body as { version: number }).version !== match.version)
            return route.fulfill({
              status: 409,
              json: { error: { code: "match_version_conflict" } },
            });
          match.version = (match.version ?? 0) + 1;
          match.manually_selected = decision.action !== "reset";
          match.pending_spotify_id = null;
          if (decision.action === "reset" || decision.spotify_track) {
            match.status = "REVIEW_REQUIRED";
            match.target_track_id = null;
            match.manually_selected = false;
            if (decision.spotify_track) match.pending_spotify_id = linked;
            return route.fulfill({ json: match });
          }
        }
        if (decision.action === "skip") {
          match.status = "SKIPPED";
          match.target_track_id = null;
        } else {
          const candidate = decision.candidate_id ?? linked;
          if (!match.candidates.some((entry) => entry.id === candidate)) {
            match.candidates = [
              {
                ...baseCandidate,
                id: candidate,
                url: null,
                name: "Трек по ссылке",
              },
            ];
          }
          match.status = "MATCHED";
          match.target_track_id = candidate;
        }
        return route.fulfill({ json: match });
      }
      if (method === "POST" && pathname.endsWith("/search")) {
        match.candidates = [
          { ...baseCandidate, name: "Новый результат поиска" },
        ];
        return route.fulfill({ json: match });
      }
    }
    if (
      method === "POST" &&
      pathname.startsWith("/api/migrations/9/matches/")
    ) {
      const ids = (body as { match_ids: number[] }).match_ids;
      if (pathname.endsWith("/search")) {
        partialSearch = true;
        return route.fulfill({
          status: 429,
          json: {
            updated_match_ids: [ids[0]],
            failed_match_id: ids[1],
            error: { code: "spotify_quota_exceeded" },
          },
        });
      }
      for (const id of ids) rows.get(id)!.status = "SKIPPED";
      return route.fulfill({ json: { updated_match_ids: ids } });
    }
    if (pathname === "/api/migrations/9/preview" && method === "GET")
      return route.fulfill({
        json: staged
          ? {
              ...preview(),
              revision: 1,
              remaining: { search: 2, review: 1, gaps: 3, backfill: 0 },
              can_confirm: true,
              blockers: [],
            }
          : preview(),
      });
    if (pathname === "/api/migrations/9/import" && method === "POST") {
      if (stale) {
        stale = false;
        return route.fulfill({
          status: 409,
          json: { error: { code: "import_preview_changed" } },
        });
      }
      if ((body as { preview_token: string }).preview_token !== tokens.fresh) {
        throw new Error("Confirmation reused an outdated preview");
      }
      phase = "IMPORTING";
      return route.fulfill({ json: preview() });
    }
    throw new Error(`Unexpected request ${method} ${pathname}`);
  });
  return { calls, partial: () => partialSearch };
}

test("opens review from progress and requests filtered, sorted and paginated rows", async ({
  page,
}) => {
  const { calls } = await mockReview(page, true);
  await page.goto("/#migration/9");
  await page.getByRole("link", { name: "Проверить совпадения" }).click();
  await expect(page).toHaveURL(/#migration\/9\/review$/);
  await expect(
    page.getByRole("heading", { name: "Проверка совпадений" }),
  ).toBeVisible();
  await expect(
    page.getByRole("table").getByRole("link", { name: "Спорный трек" }),
  ).toBeVisible();
  await expect(
    page.getByRole("table").getByRole("link", { name: "Готовый трек" }),
  ).toHaveCount(0);
  await page.getByRole("button", { name: "Следующая страница" }).click();
  await expect(page.getByText("26–28 из 28")).toBeVisible();

  await page.getByLabel("Статус").selectOption("all");
  await page.getByLabel("Сортировка").selectOption("score_desc");
  await expect(page.getByRole("row").nth(1)).toContainText("Готовый трек");
  await page.getByLabel("Название или исполнитель").fill("ёлка");
  await page.getByRole("button", { name: "Найти", exact: true }).click();
  await expect(page.getByText("1–1 из 1")).toBeVisible();
  await expect(page.getByRole("table").getByText("Ёлка").first()).toBeVisible();
  expect(
    calls.some(({ params }) => params.get("offset") === "25"),
  ).toBeTruthy();
  expect(
    calls.some(
      ({ params }) =>
        params.get("q") === "ёлка" && params.get("sort") === "score_desc",
    ),
  ).toBeTruthy();
  await page.setViewportSize({ width: 360, height: 800 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(
    360,
  );
});

test("reviews visible candidates, changes the query, selects a candidate and advances without the table", async ({
  page,
}) => {
  const { calls } = await mockReview(page);
  await page.goto(reviewUrl);
  await page.getByRole("button", { name: "Проверить Спорный трек" }).click();
  const dialog = page.getByRole("dialog", { name: "Проверка трека" });
  await expect(dialog.getByText("Первый альбом")).toBeVisible();
  await expect(dialog.getByText("Live 2012, Explicit")).toBeVisible();
  await expect(dialog.getByText("USAAA0600001")).toBeVisible();
  await expect(dialog.getByText("USAAA0600002").first()).toBeVisible();
  await expect(dialog.getByText("3:07").first()).toBeVisible();
  await expect(dialog.getByText("Вариант F")).toHaveCount(0);
  await expect(
    dialog.getByRole("link", { name: "Открыть в Spotify" }).first(),
  ).toHaveAttribute("href", baseCandidate.url!);
  await expect(
    dialog.getByRole("link", { name: "Открыть в Яндекс Музыке" }),
  ).toHaveAttribute("href", first.track.source_url!);
  const known = dialog
    .locator(".review-candidate")
    .filter({ hasText: "Концертная запись" });
  await known.getByText("Почему такая оценка").click();
  await expect(
    known.getByText("Длительность сильно различается"),
  ).toBeVisible();
  await expect(
    dialog
      .locator(".review-candidate")
      .filter({ hasText: "Вариант B" })
      .getByRole("button", { name: "Выбрать" }),
  ).toBeDisabled();
  await dialog.getByLabel("Поисковый запрос").fill("другая версия live");
  await dialog.getByRole("button", { name: "Найти", exact: true }).click();
  await expect(dialog.getByText("Новый результат поиска")).toBeVisible();
  await dialog.getByRole("button", { name: "Выбрать", exact: true }).click();
  await expect(
    dialog.getByRole("heading", { name: "Трек без совпадения" }),
  ).toBeVisible();
  await expect(
    dialog.getByText("Выбран трек для «Спорный трек»."),
  ).toBeVisible();
  await dialog.getByRole("button", { name: "Закрыть" }).click();
  await page.getByLabel("Статус").selectOption("all");
  await page.getByRole("button", { name: "Изменить Спорный трек" }).click();
  await dialog.getByRole("button", { name: "Удалить из кеша" }).click();
  await expect(dialog.getByText(/Кеш этого трека очищен/)).toBeVisible();
  await dialog.getByRole("button", { name: "Следующий для проверки" }).click();
  await expect(
    dialog.getByRole("heading", { name: "Трек без совпадения" }),
  ).toBeVisible();
  await dialog
    .getByLabel("Ссылка или URI Spotify")
    .fill(`spotify:track:${linked}`);
  await dialog.getByRole("button", { name: "Выбрать по ссылке" }).click();
  await expect(
    dialog.getByText(/Дальше по списку треков для проверки нет/),
  ).toBeVisible();
  await dialog.getByRole("button", { name: "Пропустить трек" }).click();
  await expect(dialog.getByText("Трек пропущен.")).toBeVisible();
  await dialog.getByRole("button", { name: "Закрыть" }).click();
  await page.getByLabel("Статус").selectOption("attention");
  await expect(
    page.getByText("Треков, требующих внимания, нет."),
  ).toBeVisible();
  expect(
    calls.find(({ path }) => path === "/api/matches/101/search")?.body,
  ).toEqual({ query: "другая версия live" });
  expect(
    calls.some(({ params }) => params.get("after_track_id") === "1"),
  ).toBeTruthy();
  expect(calls.filter(({ path }) => path.endsWith("/import"))).toHaveLength(0);
});

test("keeps the unfinished selection on a partial bulk search and skips just those tracks", async ({
  page,
}) => {
  const { calls, partial } = await mockReview(page);
  await page.goto(reviewUrl);
  await page.getByRole("checkbox", { name: "Выбрать все на странице" }).check();
  await page.getByRole("button", { name: "Повторить поиск выбранных" }).click();
  await expect(page.getByRole("alert")).toContainText(
    "Квота Spotify исчерпана.",
  );
  await expect(page.getByText("Поиск завершён: 1 из 2.")).toBeVisible();
  await expect(
    page.getByRole("checkbox", { name: "Выбрать Трек без совпадения" }),
  ).toBeChecked();
  await expect(
    page.getByRole("checkbox", { name: "Выбрать Спорный трек" }),
  ).not.toBeChecked();
  await page.getByRole("button", { name: "Пропустить выбранные" }).click();
  await expect(page.getByText("Пропущено: 1.")).toBeVisible();
  expect(partial()).toBeTruthy();
  expect(
    calls.find(({ path }) => path.endsWith("/matches/search"))?.body,
  ).toEqual({ match_ids: [101, 102] });
  expect(
    calls.find(({ path }) => path.endsWith("/matches/skip"))?.body,
  ).toEqual({ match_ids: [102] });
});

test("shows blockers and destination counts, and requires a new explicit confirmation for a changed plan", async ({
  page,
}) => {
  const { calls } = await mockReview(page);
  const writes = () => calls.filter(({ path }) => path.endsWith("/import"));
  await page.goto(reviewUrl);
  await page.getByRole("button", { name: "Предпросмотр импорта" }).click();
  const dialog = page.getByRole("dialog", { name: "Сводка импорта" });
  const confirm = dialog.getByRole("button", {
    name: "Подтвердить импорт в Spotify",
  });
  await expect(
    dialog.getByText("Проверь спорные совпадения или пропусти их."),
  ).toBeVisible();
  await expect(confirm).toBeDisabled();
  expect(writes()).toHaveLength(0);
  await dialog.getByRole("button", { name: "Назад к проверке" }).click();
  await page.getByRole("checkbox", { name: "Выбрать Спорный трек" }).check();
  await page.getByRole("button", { name: "Пропустить выбранные" }).click();

  await page.getByRole("button", { name: "Предпросмотр импорта" }).click();
  await expect(
    dialog.getByText("Приватный плейлист «Копия лайков»"),
  ).toBeVisible();
  await expect(dialog.getByText("Liked Songs", { exact: true })).toBeVisible();
  await expect(dialog.getByText(/Тестовый аккаунт/)).toBeVisible();
  await expect(confirm).toBeEnabled();
  expect(writes()).toHaveLength(0);
  await confirm.click();
  await expect(dialog.getByRole("alert")).toContainText("План изменился.");
  await expect(dialog.getByText("· готовы 4 из 8")).toBeVisible();
  expect(writes().map(({ body }) => body)).toEqual([
    { preview_token: tokens.stale },
  ]);
  await confirm.click();
  await expect(dialog.getByText("Импорт подтверждён.")).toBeVisible();
  await expect(confirm).toHaveCount(0);
  expect(writes().map(({ body }) => body)).toEqual([
    { preview_token: tokens.stale },
    { preview_token: tokens.fresh },
  ]);
  await dialog.getByRole("link", { name: "К прогрессу" }).click();
  await expect(page).toHaveURL(/#migration\/9$/);
  await expect(
    page.getByRole("heading", { name: "Миграция №9" }),
  ).toBeVisible();
});

test("local review defers without writes, queues a URI, undoes and skips without Spotify", async ({
  page,
}) => {
  const { calls } = await mockReview(page, false, true);
  const remote: string[] = [];
  page.on("request", (req) => {
    if (/scdn\.co|spotify\.com|avatars\.yandex/.test(req.url()))
      remote.push(req.url());
  });
  await page.goto("/#migration/9");
  await page.getByRole("link", { name: "Проверить совпадения" }).click();
  await expect(page.getByText(/Повтор возможен с/)).toBeVisible();
  await expect(
    page.getByRole("button", { name: "Предпросмотр импорта" }),
  ).toHaveCount(0);
  await page.getByRole("button", { name: "Проверить Спорный трек" }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByLabel("Поисковый запрос")).toHaveCount(0);
  await dialog.getByRole("button", { name: "Отложить" }).click();
  await expect(dialog.getByText("Трек без совпадения")).toBeVisible();
  expect(calls.some((c) => c.method === "PATCH")).toBeFalsy();
  await dialog
    .getByLabel("Ссылка или URI Spotify")
    .fill("spotify:track:" + linked);
  await dialog.getByRole("button", { name: "Сохранить ссылку" }).click();
  await expect(dialog.getByText(/Ожидает проверки ·/)).toBeVisible();
  await dialog.getByRole("button", { name: "Отменить решение" }).click();
  await expect(dialog.getByText(/Решение отменено/)).toBeVisible();
  await dialog.getByRole("button", { name: "Пропустить трек" }).click();
  await expect(dialog.getByText("Трек пропущен.")).toBeVisible();
  expect(calls.filter((c) => c.method === "PATCH").map((c) => c.body)).toEqual([
    {
      action: "select",
      spotify_track: "spotify:track:" + linked,
      local_only: true,
      version: 0,
    },
    { action: "reset", version: 1 },
    { action: "skip", version: 2 },
  ]);
  expect(remote).toEqual([]);
  expect(calls.some((c) => c.path.endsWith("/search"))).toBeFalsy();
});

test("stale local decision requires reloading the saved choice", async ({
  page,
}) => {
  await mockReview(page, false, true);
  await page.goto(reviewUrl);
  await page.getByRole("button", { name: "Проверить Спорный трек" }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByText("Первый альбом")).toBeVisible();
  // Another tab saves the same match through the shared mock API.
  const status = await page.evaluate(
    async () =>
      (
        await fetch("/api/matches/101", {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ action: "skip", version: 0 }),
        })
      ).status,
  );
  expect(status).toBe(200);
  await dialog
    .getByRole("button", { name: "Выбрать", exact: true })
    .first()
    .click();
  await expect(dialog.getByText(/Решение уже изменилось/)).toBeVisible();
  await dialog.getByRole("button", { name: "Загрузить ещё раз" }).click();
  await expect(dialog.getByText("Пропущено", { exact: true })).toBeVisible();
  await expect(
    dialog.getByRole("button", { name: "Отменить решение" }),
  ).toBeEnabled();
});

test("compares repeats and gaps and recomputes order after a manual choice", async ({
  page,
}) => {
  const { calls } = await mockReview(page);
  await page.goto(reviewUrl);
  await page.getByRole("button", { name: "Порядок треков" }).click();
  const order = page.getByRole("dialog", { name: "Порядок треков" });
  await expect(order.locator("tbody tr")).toHaveCount(4);
  await page.setViewportSize({ width: 360, height: 800 });
  expect(
    await order
      .locator(".order-scroll")
      .evaluate((el) => el.scrollWidth <= el.clientWidth),
  ).toBe(true);
  await page.setViewportSize({ width: 1280, height: 800 });
  await expect(order.getByText("Нужно выбрать запись")).toBeVisible();
  await order.getByRole("button", { name: "Как будет в Spotify" }).click();
  await expect(order.locator("tbody tr")).toHaveCount(2);
  await order.getByRole("button", { name: "Сравнение" }).click();
  await order.getByLabel("Показать").selectOption("gaps");
  await expect(order.locator("tbody tr")).toHaveCount(2);
  await order.getByLabel("Показать").selectOption("all");
  await order.getByRole("button", { name: "Проверить позицию 2" }).click();
  const dialog = page.getByRole("dialog", { name: "Проверка трека" });
  await dialog
    .getByRole("button", { name: "Выбрать", exact: true })
    .first()
    .click();
  await expect(
    dialog.getByRole("heading", { name: "Трек без совпадения" }),
  ).toBeVisible();
  await dialog.getByRole("button", { name: "Закрыть" }).click();
  await expect(order.getByText(/Одно решение/)).toBeVisible();
  await expect(
    order.locator("tbody tr").nth(2).locator("td").nth(2),
  ).toHaveText("3");
  await order.getByLabel("Плейлист", { exact: true }).selectOption("4");
  await order.getByLabel("Исходный номер").fill("101");
  await order.getByRole("button", { name: "Перейти" }).click();
  await expect(order.locator("[data-jump] td").first()).toHaveText("101");
  await order.getByLabel("Плейлист", { exact: true }).selectOption("3");
  await expect(order.getByText("Плейлист пуст.")).toBeVisible();
  expect(calls.some((c) => c.path.endsWith("/import"))).toBeFalsy();
});

test("opens likes from the summary and requests a fresh preview for a private copy", async ({
  page,
}) => {
  const { calls } = await mockReview(page);
  await page.goto(reviewUrl);
  await page.getByRole("button", { name: "Предпросмотр импорта" }).click();
  const preview = page.getByRole("dialog", { name: "Сводка импорта" });
  await preview.getByRole("button", { name: "Порядок треков" }).click();
  const order = page.getByRole("dialog", { name: "Порядок треков" });
  await expect(order.getByLabel("Плейлист", { exact: true })).toHaveValue("1");
  const compact = order.getByRole("button", { name: "Как будет в Spotify" });
  await expect(compact).toBeDisabled();
  await order.getByLabel("Создать приватную копию лайков").check();
  await compact.click();
  await expect(order.getByText(/В плейлисте · 2/)).toBeVisible();
  await order.getByRole("button", { name: "К сводке импорта" }).click();
  await expect(preview.getByRole("checkbox")).toBeChecked();
  expect(
    calls
      .filter((c) => c.path.endsWith("/preview"))
      .at(-1)
      ?.params.get("copy_likes_to_playlist"),
  ).toBe("true");
  expect(calls.some((c) => c.path.endsWith("/import"))).toBeFalsy();
});

test("confirms only the previewed portion during search quota wait", async ({
  page,
}) => {
  const { calls } = await mockReview(page, false, true, true);
  await page.goto(reviewUrl);
  await page.getByRole("button", { name: "Перенести готовые сейчас" }).click();
  await expect(
    page.getByText("Останется в поиске — 2, на проверке — 1, в пропусках — 3."),
  ).toBeVisible();
  expect(
    calls.find((c) => c.path.endsWith("/preview"))?.params.get("staged"),
  ).toBe("true");
  expect(calls.some((c) => c.method === "POST")).toBe(false);
  await page.getByRole("button", { name: "Подтвердить порцию" }).click();
  await expect(page.getByText("Импорт подтверждён.")).toBeVisible();
  expect(calls.filter((c) => c.method === "POST").map((c) => c.body)).toEqual([
    { preview_token: tokens.fresh, staged: true },
  ]);
});

test("edits occurrence order by number, keyboard and drag without changing Spotify", async ({
  page,
}) => {
  await mockReview(page);
  let order = [0, 1, 2, 3],
    previous: number[] | undefined,
    version = 0;
  await page.route("**/api/migrations/9/tracks?**", async (route) => {
    const params = new URL(route.request().url()).searchParams;
    if (!params.has("order_view")) return route.fallback();
    const items = order.map((position, draft_position) => ({
      position,
      draft_position,
      target_position: draft_position,
      decision: "READY",
      occurrences: 1,
      error: null,
      track: resolved.track,
      match: resolved,
    }));
    return route.fulfill({
      json: {
        source_total: 4,
        total: 4,
        ordered: true,
        destination_total: 4,
        liked_total: null,
        items,
        draft: { version, undo: !!previous, changed: !!version, move: null },
      },
    });
  });
  await page.route("**/api/migrations/9/playlists/2/order", async (route) => {
    const change = route.request().postDataJSON();
    expect(change.version).toBe(version++);
    if (change.action === "move") {
      previous = [...order];
      order.splice(order.indexOf(change.source), 1);
      order.splice(change.to, 0, change.source);
    } else if (change.action === "undo") {
      order = previous!;
      previous = undefined;
    } else {
      expect(change.action).toBe("reset");
      order = [0, 1, 2, 3];
    }
    await route.fulfill({ json: { ok: true } });
  });
  await page.goto(reviewUrl);
  await page.getByRole("button", { name: "Порядок треков" }).click();
  const dialog = page.getByRole("dialog", { name: "Порядок треков" });
  const input = dialog.getByLabel("Новое место позиции 3");
  await input.fill("1");
  await input.press("Enter");
  await expect(input).toHaveValue("1");
  await dialog.getByRole("button", { name: "Ниже, позиция 3" }).press("Enter");
  await expect(input).toHaveValue("2");
  await dialog.getByRole("button", { name: "Отменить шаг" }).click();
  await expect(input).toHaveValue("1");
  const rows = dialog.locator("tbody tr");
  await rows.first().dragTo(rows.last());
  await expect(input).toHaveValue("4");
  await dialog
    .getByRole("button", { name: "Восстановить порядок Яндекса" })
    .click();
  await expect(input).toHaveValue("3");
  await page.setViewportSize({ width: 360, height: 800 });
  expect(
    await dialog
      .locator(".order-scroll")
      .evaluate((el) => el.scrollWidth <= el.clientWidth),
  ).toBe(true);
  await dialog.getByLabel("Показать").selectOption("ready");
  await expect(input).toHaveCount(0);
  expect(version).toBe(5);
});

test("completed playlist shows a separate range confirmation tied to its snapshot", async ({
  page,
}) => {
  await mockReview(page);
  const changes: unknown[] = [];
  await page.route("**/api/migrations/9/tracks?**", async (route) => {
    const params = new URL(route.request().url()).searchParams;
    if (!params.has("order_view"))
      return route.fulfill({
        json: {
          migration_status: "COMPLETED",
          order_playlists: [{ id: 2, name: "Копия", likes: false }],
          items: [],
          total: 0,
          offset: 0,
          limit: 50,
        },
      });
    const changed = changes.length === 0;
    return route.fulfill({
      json: {
        source_total: 2,
        total: 2,
        ordered: true,
        destination_total: 2,
        liked_total: null,
        items: [1, 0].map((position, n) => ({
          position,
          draft_position: n,
          target_position: n,
          recorded_position: changed ? position : n,
          decision: "READY",
          occurrences: 1,
          error: null,
          track: resolved.track,
          match: resolved,
        })),
        draft: {
          version: 3,
          changed,
          can_apply: true,
          snapshot: "v1",
          target_id: "A".repeat(22),
          differences: changed ? 2 : 0,
          move: changed ? { start: 1, length: 1, before: 0 } : null,
        },
      },
    });
  });
  await page.route("**/api/migrations/9/playlists/2/order", async (route) => {
    changes.push(route.request().postDataJSON());
    await route.fulfill({ json: { ok: true } });
  });
  await page.goto(reviewUrl);
  await page.getByRole("button", { name: "Порядок треков" }).click();
  await expect(page.getByText(/переместить трек №2 на место №1/)).toBeVisible();
  expect(changes).toHaveLength(0);
  const apply = page.getByRole("button", {
    name: "Подтвердить перестановку в Spotify",
  });
  await apply.click();
  await expect(apply).toHaveCount(0);
  expect(changes).toEqual([
    {
      action: "apply",
      version: 3,
      snapshot: "v1",
      target_id: "A".repeat(22),
      copy_likes_to_playlist: false,
    },
  ]);
});

test("filters the fresh likes snapshot independently of match status", async ({
  page,
}) => {
  await mockReview(page);
  const groups: string[] = [];
  await page.route("**/api/migrations/9/tracks?**", async (route) => {
    const params = new URL(route.request().url()).searchParams;
    const group = params.get("like_group");
    if (group) groups.push(group);
    const match = group === "transferred" ? resolved : second;
    await route.fulfill({
      json: {
        migration_status: "AWAITING_REVIEW",
        like_summary: {
          previous_id: 7,
          new: 100,
          unresolved: 1,
          transferred: 2,
          restore: false,
        },
        items: [{ track: match.track, match }],
        total: 1,
        limit: 50,
        offset: 0,
      },
    });
  });
  await page.goto(reviewUrl);
  const section = page.getByRole("region", { name: "Сравнение лайков" });
  await expect(
    section.getByText("Последний завершённый перенос №7"),
  ).toBeVisible();
  for (const name of [
    "Новые · 100",
    "Ранее не перенесены · 1",
    "Уже перенесены · 2",
  ]) {
    await section.getByRole("button", { name }).click();
    await expect(section.getByRole("button", { name })).toBeEnabled();
  }
  await expect(page.getByRole("table")).toContainText("Готовый трек");
  await expect(page.getByLabel("Статус")).toHaveValue("all");
  expect(groups).toEqual(["new", "unresolved", "transferred"]);
});

test("explicit review keeps legacy suggestions out of bulk approval", async ({
  page,
}) => {
  await mockReview(page);
  const row = {
    source: "Тест",
    target: "Тест Spotify",
    spotify: target,
    explicit: true,
    score: 100,
    album: "Альбом",
  };
  let body;
  await page.route("**/migrations/9/explicit**", (route) => {
    const applied = route.request().url().endsWith("/apply");
    if (applied) body = route.request().postDataJSON();
    return route.fulfill({
      json: {
        token: "v1",
        total: 2,
        known: 2,
        undo: applied ? 1 : 0,
        rows: applied
          ? []
          : [
              { ...row, id: 1, kind: "full" },
              { ...row, id: 2, kind: "individual" },
            ],
      },
    });
  });
  await page.goto(reviewUrl);
  await page.getByText("Переоценка Explicit без запросов к Spotify").click();
  await page.getByText("Выбрать полную выдачу").click();
  await page.getByText("Подтвердить выбранные (1)").click();
  await expect(
    page.getByText("Отменить последнее подтверждение (1)"),
  ).toBeVisible();
  expect(body).toEqual({ token: "v1", ids: [1] });
});

const chooseFirst = (page: Page) =>
  page
    .getByRole("dialog", { name: "Проверка трека" })
    .getByRole("button", { name: "Выбрать", exact: true })
    .first();

test("moves to the next track after a choice without choosing on it", async ({
  page,
}) => {
  const { calls } = await mockReview(page, true);
  // The following track has candidates under the same pointer position.
  await page.route("**/api/matches/102", (route) =>
    route.fulfill({
      json: { ...second, candidates: [baseCandidate] },
    }),
  );
  await page.goto(reviewUrl);
  await page.getByRole("button", { name: "Проверить Спорный трек" }).click();
  const dialog = page.getByRole("dialog", { name: "Проверка трека" });
  await chooseFirst(page).dblclick();
  await expect(
    dialog.getByRole("heading", { name: "Трек без совпадения" }),
  ).toBeVisible();
  await expect(chooseFirst(page)).toBeDisabled();
  await expect(chooseFirst(page)).toBeEnabled();
  expect(calls.filter((c) => c.method === "PATCH")).toHaveLength(1);
});

test("stays on the track when saving fails", async ({ page }) => {
  await mockReview(page);
  await page.route("**/api/matches/101", async (route) => {
    if (route.request().method() !== "PATCH") return route.fallback();
    await route.fulfill({
      status: 500,
      json: { error: { code: "internal_error" } },
    });
  });
  await page.goto(reviewUrl);
  await page.getByRole("button", { name: "Проверить Спорный трек" }).click();
  const dialog = page.getByRole("dialog", { name: "Проверка трека" });
  await chooseFirst(page).click();
  await expect(dialog.getByRole("alert")).toBeVisible();
  await expect(
    dialog.getByRole("heading", { name: "Спорный трек" }),
  ).toBeVisible();
});

test("moves on after a local choice without Spotify requests", async ({
  page,
}) => {
  const { calls } = await mockReview(page, false, true);
  await page.goto(reviewUrl);
  await page.getByRole("button", { name: "Проверить Спорный трек" }).click();
  await chooseFirst(page).click();
  await expect(
    page.getByRole("heading", { name: "Трек без совпадения" }),
  ).toBeVisible();
  expect(calls.filter((c) => c.method === "PATCH")).toHaveLength(1);
  expect(calls.some((c) => c.method === "POST")).toBeFalsy();
});
