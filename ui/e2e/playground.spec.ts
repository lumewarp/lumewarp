import { expect, test, type Page } from "@playwright/test";

import { control } from "./helpers";
import { signIn, TEAM_ADMIN, VIEWER } from "./selfService";

/*
 * The Playground page against the real control plane for the session, with the playground API mocked: the
 * list of usable keys and the chat completion stream. No gateway is needed.
 */

const KEY = {
  id: "11111111-1111-4111-8111-111111111111",
  name: "pg-key",
  zone: "default",
  display_prefix: "lw_abcd",
  team_id: "22222222-2222-4222-8222-222222222222",
  team_name: "pg-team",
  models: ["gpt-a", "gpt-b"],
  owner_kind: "user",
  service_account_name: null,
};

const SA_KEY = {
  id: "33333333-3333-4333-8333-333333333333",
  name: "pg-sa-key",
  zone: "default",
  display_prefix: "lw_sa01",
  team_id: KEY.team_id,
  team_name: KEY.team_name,
  models: ["gpt-a"],
  owner_kind: "service_account",
  service_account_name: "pg-bot",
};

const sse = (...chunks: object[]) => chunks.map((c) => `data: ${JSON.stringify(c)}\n\n`).join("") + "data: [DONE]\n\n";
const delta = (content: object, extra: object = {}) => ({
  id: "c1",
  object: "chat.completion.chunk",
  created: 1,
  model: "gpt-a",
  choices: [{ index: 0, delta: content, finish_reason: null }],
  ...extra,
});

async function mockInfo(page: Page, body: object) {
  await page.route(
    (url) => url.pathname === "/api/v1/playground",
    (route) => route.fulfill({ json: body }),
  );
}

test("sends the act-as and CSRF headers, streams text and shows the request id and usage", async ({ page }) => {
  await mockInfo(page, { enabled: true, keys: [KEY], reasoning: { "gpt-a": { levels: ["low", "xhigh"], default_level: "xhigh" } } });
  let seen: { headers: Record<string, string>; body: { model: string; messages: { role: string; content: string }[]; temperature?: number; reasoning_effort?: string; stream?: boolean; chat_template_kwargs?: unknown } } | undefined;
  await page.route("**/api/v1/playground/v1/chat/completions", async (route) => {
    seen = { headers: route.request().headers(), body: route.request().postDataJSON() };
    await route.fulfill({
      status: 200,
      headers: { "content-type": "text/event-stream", "x-lumewarp-request-id": "req-123" },
      body: sse(
        delta({ reasoning_content: "thinking hard" }),
        delta({ content: "\n\n " }),
        delta({ content: "Hello " }),
        delta({ content: "**world**" }),
        {
          id: "c1",
          object: "chat.completion.chunk",
          created: 1,
          model: "gpt-a",
          choices: [{ index: 0, delta: {}, finish_reason: "stop" }],
          usage: { prompt_tokens: 7, completion_tokens: 3, total_tokens: 10 },
        },
      ),
    });
  });

  await signIn(page, VIEWER, "/playground");
  await expect(page.getByRole("heading", { name: "Playground", level: 1 })).toBeVisible();
  await expect(page.getByRole("link", { name: "Playground" })).toBeVisible();

  await page.getByLabel("Request body (JSON)").fill('{"temperature": 0.2, "model": "ignored", "chat_template_kwargs": {"enable_thinking": false}}');
  // The model maps reasoning levels: the default is named, and a chosen level is sent.
  await expect(page.getByLabel("Reasoning effort")).toContainText("Model default (xhigh)");
  await page.getByLabel("Reasoning effort").click();
  await page.getByRole("option", { name: "low", exact: true }).click();
  // An example prompt fills the message box without sending it.
  await page.getByTestId("example-prompts").getByRole("button").first().click();
  await expect(page.getByLabel("Message")).toHaveValue(/sky is blue/);
  await expect(page.getByLabel("Message")).toBeFocused();
  await page.getByLabel("Message").fill("Hi there");
  await page.getByLabel("Message").press("Enter");

  await expect(page.getByTestId("assistant-text")).toHaveText("Hello world");
  await expect(page.getByTestId("assistant-text").locator("strong")).toHaveText("world");
  await expect(page.getByTestId("turn-meta")).toContainText(/TTFT \d+ ms/);
  await expect(page.getByTestId("turn-meta")).toContainText("req-123");
  await expect(page.getByTestId("turn-meta")).toContainText("Output tokens3");
  // Reasoning is collapsed until opened.
  await expect(page.getByTestId("reasoning-text")).toHaveCount(0);
  await page.getByRole("button", { name: /Thought for/ }).click();
  await expect(page.getByTestId("reasoning-text")).toHaveText("thinking hard");

  expect(seen?.headers["x-lumewarp-act-as"]).toBe(KEY.id);
  expect(seen?.headers["x-lumewarp-csrf"]).toBeTruthy();
  expect(seen?.headers["authorization"]).toBeUndefined();
  expect(seen?.body.model).toBe("gpt-a");
  expect(seen?.body.messages).toEqual([{ role: "user", content: "Hi there" }]);
  expect(seen?.body.temperature).toBe(0.2);
  expect(seen?.body.reasoning_effort).toBe("low");
  expect(seen?.body.chat_template_kwargs).toEqual({ enable_thinking: false });
  expect(seen?.body.stream).toBe(true);

  // A long transcript scrolls inside the chat card; the page itself never scrolls.
  await page.getByTestId("assistant-text").evaluate((el) => {
    el.textContent = "line\n".repeat(400);
  });
  expect(await page.evaluate(() => document.documentElement.scrollHeight <= window.innerHeight)).toBe(true);
  const log = page.getByRole("log", { name: "Transcript" });
  expect(await log.evaluate((el) => el.scrollHeight > el.clientHeight)).toBe(true);

  await page.getByRole("button", { name: "Clear" }).click();
  await expect(page.getByTestId("turn-assistant")).toHaveCount(0);
});

test("groups keys by zone and chats as the chosen service-account key", async ({ page }) => {
  await mockInfo(page, { enabled: true, keys: [KEY, SA_KEY] });
  let actAs: string | undefined;
  await page.route("**/api/v1/playground/v1/chat/completions", async (route) => {
    actAs = route.request().headers()["x-lumewarp-act-as"];
    await route.fulfill({ status: 200, headers: { "content-type": "text/event-stream" }, body: sse(delta({ content: "ok" })) });
  });
  await signIn(page, TEAM_ADMIN, "/playground");

  const picker = await control(page, "Key");
  await expect(picker.getByTestId("key-pill")).toContainText("pg-key");
  await picker.click();
  const popupId = await picker.getAttribute("aria-controls");
  expect(popupId).toBeTruthy();
  const popup = page.locator(`[id="${popupId}"]`);
  // Keys are grouped by zone, whoever owns them.
  await expect(popup.getByTestId("playground-zone-default")).toContainText("pg-key");
  await expect(popup.getByTestId("playground-zone-default")).toContainText("pg-sa-key");
  const option = page.getByRole("option", { name: "pg-sa-key pg-team / pg-bot", exact: true });
  await expect(option).toBeVisible();
  await option.click();
  await expect(picker.getByTestId("key-pill")).toContainText("pg-sa-key");

  await page.getByLabel("Message").fill("Hi");
  await page.getByLabel("Message").press("Enter");
  await expect(page.getByTestId("assistant-text")).toHaveText("ok");
  expect(actAs).toBe(SA_KEY.id);
});

test("shows a gateway error inline in the transcript", async ({ page }) => {
  await mockInfo(page, { enabled: true, keys: [KEY] });
  await page.route("**/api/v1/playground/v1/chat/completions", (route) =>
    route.fulfill({
      status: 429,
      headers: { "x-lumewarp-request-id": "req-429" },
      json: { error: { message: "Rate limit exceeded", type: "rate_limit_error", code: "rate_limited" } },
    }),
  );
  await signIn(page, VIEWER, "/playground");
  await page.getByLabel("Message").fill("Hi");
  await page.getByRole("button", { name: "Send" }).click();
  await expect(page.getByTestId("turn-error")).toContainText("Rate limit exceeded");
  await expect(page.getByTestId("turn-meta")).toContainText("req-429");
});

test("says so when the playground is not configured", async ({ page }) => {
  await mockInfo(page, { enabled: false, keys: [] });
  await signIn(page, VIEWER, "/playground");
  await expect(page.getByTestId("playground-disabled")).toContainText("isn't set up yet");
  await expect(page.getByTestId("playground-zone-unavailable")).toHaveCount(0);
  await expect(page.getByLabel("Message")).toHaveCount(0);
});

test("links to Home when there is no usable key", async ({ page }) => {
  await mockInfo(page, { enabled: true, keys: [] });
  await signIn(page, VIEWER, "/playground");
  const empty = page.getByTestId("playground-no-keys");
  await expect(empty).toBeVisible();
  await empty.getByRole("link", { name: "Home" }).click();
  await expect(page).toHaveURL(/\/$/);
});

test("does not send a failed turn again", async ({ page }) => {
  await mockInfo(page, { enabled: true, keys: [KEY] });
  const bodies: { messages: { role: string; content: string }[] }[] = [];
  await page.route("**/api/v1/playground/v1/chat/completions", async (route) => {
    bodies.push(route.request().postDataJSON());
    if (bodies.length === 1) {
      await route.fulfill({ status: 429, json: { error: { code: "rate_limited", message: "Rate limit exceeded" } } });
    } else {
      await route.fulfill({ status: 200, headers: { "content-type": "text/event-stream" }, body: sse(delta({ content: "ok" })) });
    }
  });
  await signIn(page, VIEWER, "/playground");
  await page.getByLabel("Message").fill("first");
  await page.getByRole("button", { name: "Send" }).click();
  await expect(page.getByTestId("turn-error")).toBeVisible();
  await page.getByLabel("Message").fill("second");
  await page.getByRole("button", { name: "Send" }).click();
  await expect(page.getByTestId("assistant-text")).toHaveText("ok");
  expect(bodies[1]?.messages).toEqual([{ role: "user", content: "second" }]);
  await expect(page.getByTestId("turn-user")).toHaveCount(2);
});

test("an answer cut off mid-stream is kept with a warning and stays in the history", async ({ page }) => {
  await mockInfo(page, { enabled: true, keys: [KEY] });
  const bodies: { messages: { role: string; content: string }[] }[] = [];
  let calls = 0;
  await page.route("**/api/v1/playground/v1/chat/completions", async (route) => {
    bodies.push(route.request().postDataJSON());
    calls += 1;
    const body =
      calls === 1
        ? `data: ${JSON.stringify(delta({ content: "partial answer" }))}\n\ndata: {broken\n\n`
        : sse(delta({ content: "ok" }));
    await route.fulfill({ status: 200, headers: { "content-type": "text/event-stream" }, body });
  });
  await signIn(page, VIEWER, "/playground");
  await page.getByLabel("Message").fill("first");
  await page.getByLabel("Message").press("Enter");
  await expect(page.getByTestId("assistant-text").first()).toHaveText("partial answer");
  await expect(page.getByTestId("turn-warning")).toContainText("stopped before it finished");
  await expect(page.getByTestId("turn-error")).toHaveCount(0);
  await page.getByLabel("Message").fill("second");
  await page.getByLabel("Message").press("Enter");
  await expect(page.getByTestId("assistant-text").nth(1)).toHaveText("ok");
  expect(bodies[1]?.messages).toEqual([
    { role: "user", content: "first" },
    { role: "assistant", content: "partial answer" },
    { role: "user", content: "second" },
  ]);
});

test("fits the viewport below the status banner, so only the transcript scrolls", async ({ page }) => {
  await mockInfo(page, { enabled: true, keys: [KEY] });
  const since = new Date().toISOString();
  await page.route(
    (url) => url.pathname === "/api/v1/status",
    (route) =>
      route.fulfill({
        json: {
          items: [
            { name: "gpt-a", zone: "default", state: "down", summary: "A backend is unavailable.", since },
            { name: "gpt-b", zone: "default", state: "congested", summary: null, since },
          ],
        },
      }),
  );
  await page.setViewportSize({ width: 1400, height: 800 });
  await signIn(page, VIEWER, "/playground");
  await expect(page.getByTestId("status-banner")).toBeVisible();
  await expect(page.getByTestId("playground-chat")).toBeVisible();
  const overflow = () => page.evaluate(() => document.documentElement.scrollHeight - window.innerHeight);
  await expect.poll(overflow).toBeLessThanOrEqual(0);
  // Opening the list makes the banner taller; the Playground shrinks with it.
  await page.getByTestId("status-count").click();
  await expect.poll(overflow).toBeLessThanOrEqual(0);
});

test("reads the single-key localStorage format of older versions, and survives a malformed one", async ({ page }) => {
  await mockInfo(page, { enabled: true, keys: [KEY, SA_KEY] });
  await page.addInitScript((value) => localStorage.setItem("lumewarp.playground", value), JSON.stringify({ key: SA_KEY.id, model: "gpt-a" }));
  await signIn(page, TEAM_ADMIN, "/playground");
  await expect(page.getByRole("combobox", { name: "Key" })).toContainText("pg-sa-key");

  await page.unrouteAll({ behavior: "ignoreErrors" });
  await mockInfo(page, { enabled: true, keys: [KEY, SA_KEY] });
  await page.addInitScript(() => localStorage.setItem("lumewarp.playground", '{"key":7,"keys":["x"]}'));
  await page.reload();
  await expect(page.getByRole("combobox", { name: "Key" })).toContainText("pg-key");
});
