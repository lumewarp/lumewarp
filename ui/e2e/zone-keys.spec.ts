import { expect, test, type Page } from "@playwright/test";

import { dialog } from "./helpers";
import { Admin, signIn, VIEWER, VIEWER_EMAIL } from "./selfService";

/*
 * Keys, limits, usage and the Playground per zone. A second zone is declared by serve.py; the viewer is a plain
 * member of the teams below, the break-glass admin edits limits. The zone stays (it holds a key by then).
 */

const ZONE = "zk-b";
const LABEL = "Zone B";

let admin: Admin;

test.beforeEach(async ({ request }) => {
  admin = await Admin.login(request);
  // zk-b is declared by serve.py; give it the rules this spec needs (idempotent).
  await admin.patch(`/zones/${ZONE}`, {
    name: LABEL,
    color: "violet",
    key_min_creator_role: "member",
    key_max_lifetime_seconds: 7 * 86_400,
    key_expiry_required: false,
    key_max_per_member: null,
    user_keys_allowed: true,
    service_account_keys_allowed: true,
    playground_allowed: false,
    playground_gateway_url: null,
  });
});

/** The header zone of this tab, set before the app loads. */
async function inZone(page: Page, zone: string) {
  await page.addInitScript((name) => sessionStorage.setItem("lumewarp.zone", name), zone);
}

/** The page signed in as the break-glass admin. */
async function adminPage(page: Page) {
  const response = await page.request.post("/api/v1/session/break-glass", { data: { password: "e2e-break-glass-password" } });
  expect(response.status()).toBe(204);
}

test("a key created in zone B names the zone, shows its rules and is listed only there", async ({ page }) => {
  const team = await admin.ensureTeam("zk-keys");
  await admin.putMember(team.id, VIEWER_EMAIL);
  await inZone(page, ZONE);
  await signIn(page, VIEWER, "/my-keys");
  await expect(page.getByTestId("app-header")).toHaveAttribute("data-zone", ZONE);

  await page.getByTestId("team-zk-keys").getByRole("button", { name: "New key" }).click();
  const form = page.getByRole("dialog", { name: `New key in zk-keys (${LABEL})` });
  await expect(form).toBeVisible();
  await expect(form.getByTestId("zone-key-rules")).toContainText(`Keys in this team in ${LABEL} live at most 7 days.`);
  await form.getByLabel("Name", { exact: true }).fill("zk-key-b");
  await form.getByRole("button", { name: "Create key" }).click();
  await expect(page.getByRole("dialog", { name: "API key created" })).toBeVisible();
  await page.getByRole("button", { name: /saved it/ }).click();

  // Listed in zone B, with the zone on its pill tooltip; absent in the default zone.
  const keys = page.getByTestId("my-keys");
  await expect(keys.getByText("zk-key-b")).toBeVisible();
  const mine = await admin.get<{ items: { name: string; zone: string }[] }>(`/teams/${team.id}/keys?limit=200`);
  expect(mine.items.find((key) => key.name === "zk-key-b")?.zone).toBe(ZONE);

  await page.getByTestId("zone-switcher").click();
  await page.getByRole("menuitemradio", { name: /default/i }).first().click();
  await expect(page.getByTestId("app-header")).toHaveAttribute("data-zone", "default");
  await expect(page.getByTestId("my-keys").getByText("zk-key-b")).toHaveCount(0);
});

test("a rule the zone sets blocks creation with the reason", async ({ page, request }) => {
  const team = await admin.ensureTeam("zk-role");
  await admin.putMember(team.id, VIEWER_EMAIL);
  const patched = await request.patch(`/api/v1/zones/${ZONE}`, { headers: admin.headers, data: { key_min_creator_role: "team_admin" } });
  expect(patched.status(), await patched.text()).toBe(200);
  try {
    await inZone(page, ZONE);
    await signIn(page, VIEWER, "/my-keys");
    await page.getByTestId("team-zk-role").getByRole("button", { name: "New key" }).click();
    const form = page.getByRole("dialog", { name: /New key in zk-role/ });
    await expect(form.getByTestId("key-blocked")).toContainText(`Keys in ${LABEL} can only be created by a team admin or above.`);
    await expect(form.getByRole("button", { name: "Create key" })).toBeDisabled();
  } finally {
    await request.patch(`/api/v1/zones/${ZONE}`, { headers: admin.headers, data: { key_min_creator_role: "member" } });
  }
});

test("a zone that requires an expiry without a cap says so in the Expires field", async ({ page, request }) => {
  const team = await admin.ensureTeam("zk-expiry");
  await admin.putMember(team.id, VIEWER_EMAIL);
  type Rules = { id: string; key_max_lifetime_seconds: number | null; key_expiry_required: boolean };
  const before = (await admin.get<{ items: Rules[] }>("/zones")).items.find((zone) => zone.id === ZONE)!;
  const patch = (data: object) => request.patch(`/api/v1/zones/${ZONE}`, { headers: admin.headers, data });
  const patched = await patch({ key_max_lifetime_seconds: null, key_expiry_required: true });
  expect(patched.status(), await patched.text()).toBe(200);
  try {
    await inZone(page, ZONE);
    await signIn(page, VIEWER, "/");
    await page.getByTestId("team-zk-expiry").getByRole("button", { name: "New key" }).click();
    const form = page.getByRole("dialog", { name: /New key in zk-expiry/ });
    await expect(form.getByText(`Required in ${LABEL}.`, { exact: true })).toBeVisible();
    await expect(form.getByText("Empty means the key never expires.")).toHaveCount(0);
  } finally {
    await patch({ key_max_lifetime_seconds: before.key_max_lifetime_seconds, key_expiry_required: before.key_expiry_required });
  }
});

test("a zone that refuses user keys blocks creation with the reason, and flags a key made before", async ({ page, request }) => {
  const team = await admin.ensureTeam("zk-user-rule");
  await admin.putMember(team.id, VIEWER_EMAIL);
  await inZone(page, ZONE);
  await signIn(page, VIEWER, "/my-keys");

  // A key made while the zone allows it.
  await page.getByTestId("team-zk-user-rule").getByRole("button", { name: "New key" }).click();
  let form = page.getByRole("dialog", { name: /New key in zk-user-rule/ });
  await form.getByLabel("Name", { exact: true }).fill("zk-user-old");
  await form.getByRole("button", { name: "Create key" }).click();
  await page.getByRole("button", { name: /saved it/ }).click();

  const patched = await request.patch(`/api/v1/zones/${ZONE}`, { headers: admin.headers, data: { user_keys_allowed: false } });
  expect(patched.status(), await patched.text()).toBe(200);
  try {
    await page.reload();
    await page.getByTestId("team-zk-user-rule").getByRole("button", { name: "New key" }).click();
    form = page.getByRole("dialog", { name: /New key in zk-user-rule/ });
    await expect(form.getByTestId("key-blocked")).toContainText(`${LABEL} does not allow user keys.`);
    await expect(form.getByRole("button", { name: "Create key" })).toBeDisabled();
    await page.keyboard.press("Escape");

    // The key made before keeps working and says which rule it breaks.
    const badge = page.getByTestId("my-keys").getByTestId("rule-violations").first();
    await expect(badge).toBeVisible();
    await expect(badge).toHaveAttribute("aria-label", /the zone no longer allows user keys/);
  } finally {
    await request.patch(`/api/v1/zones/${ZONE}`, { headers: admin.headers, data: { user_keys_allowed: true } });
  }
});

test("the zone form switches user keys off and the zone list says so", async ({ page }) => {
  await adminPage(page);
  await page.goto("/zones");
  await page.getByRole("row").filter({ hasText: ZONE }).getByRole("button", { name: "Edit" }).click();
  const form = dialog(page);
  await form.getByLabel("Allow user keys").click();
  await form.getByRole("button", { name: "Save" }).click();
  await expect(form).toHaveCount(0);
  await expect(page.getByRole("row").filter({ hasText: ZONE })).toContainText("no user keys");
  const zones = await admin.get<{ items: { id: string; user_keys_allowed: boolean }[] }>("/zones");
  expect(zones.items.find((zone) => zone.id === ZONE)?.user_keys_allowed).toBe(false);
});

test("team limits are edited per zone: a value set in the default zone does not appear in zone B", async ({ page }) => {
  const team = await admin.ensureTeam("zk-limits");
  await adminPage(page);

  await page.goto(`/teams/${team.id}`);
  await page.getByRole("tab", { name: "Settings" }).click();
  await page.getByRole("button", { name: "Edit team" }).click();
  const form = dialog(page);
  await expect(form.getByTestId("limits-heading")).toContainText("Limits in default");
  await form.getByLabel("Requests per minute", { exact: true }).fill("11");
  await form.getByRole("button", { name: "Save" }).click();
  await expect(form).toHaveCount(0);

  const after = await admin.get<{ limits_by_zone: Record<string, { rpm_limit?: number | null }> }>(`/teams/${team.id}`);
  expect(after.limits_by_zone.default?.rpm_limit).toBe(11);
  expect(after.limits_by_zone[ZONE]?.rpm_limit ?? null).toBeNull();

  // Zone B shows its own (empty) limits, and its heading names it.
  await page.getByTestId("zone-switcher").click();
  await page.getByRole("menuitemradio", { name: new RegExp(LABEL) }).click();
  await page.getByRole("button", { name: "Edit team" }).click();
  await expect(dialog(page).getByTestId("limits-heading")).toContainText(`Limits in ${LABEL}`);
  await expect(dialog(page).getByLabel("Requests per minute", { exact: true })).toHaveValue("");
});

test("usage asks for the header zone, and All zones drops the filter and groups rows by zone", async ({ page }) => {
  await adminPage(page);
  await inZone(page, ZONE);
  const zones: (string | null)[] = [];
  const groups: (string | null)[] = [];
  await page.route("**/api/v1/usage?*", (route) => {
    const url = new URL(route.request().url());
    if (!url.pathname.endsWith("/leaderboard")) {
      zones.push(url.searchParams.get("zone"));
      groups.push(url.searchParams.get("group_by"));
    }
    return route.continue();
  });
  await page.goto("/usage");
  await expect(page.getByRole("heading", { name: "Usage", level: 1 })).toBeVisible();
  await expect.poll(() => zones.at(-1)).toBe(ZONE);

  const filters = page.getByTestId("usage-filters");
  await filters.getByRole("combobox", { name: "Zone", exact: true }).click();
  await page.getByRole("option", { name: "All zones" }).click();
  await expect.poll(() => zones.at(-1)).toBeNull();
  // Each row then names its zone.
  await expect.poll(() => groups.some((group) => group?.startsWith("zone,"))).toBe(true);
});

const PG_KEY = (id: string, name: string, zone: string, models = ["gpt-a"]) => ({
  id,
  name,
  zone,
  display_prefix: `lw_${name.slice(-4)}`,
  team_id: "22222222-2222-4222-8222-222222222222",
  team_name: "zk-pg-team",
  models,
  owner_kind: "user",
  service_account_name: null,
});
const KEY_A = PG_KEY("11111111-1111-4111-8111-111111111111", "pg-key-a", "default");
const KEY_B = PG_KEY("44444444-4444-4444-8444-444444444444", "pg-key-b", ZONE, ["gpt-b"]);

/** Mocks `GET /playground`; a later call replaces the earlier answer (the newest route wins). */
async function mockPlayground(page: Page, body: object) {
  await page.route(
    (url) => url.pathname === "/api/v1/playground",
    (route) => route.fulfill({ json: { enabled: true, ...body } }),
  );
}

/** Lets the Playground's data go stale and refetches it as a return to the tab does. Needs `page.clock.install()`. */
async function returnToTab(page: Page) {
  await page.clock.fastForward(31_000);
  const refetched = page.waitForResponse((response) => new URL(response.url()).pathname === "/api/v1/playground");
  await page.evaluate(() => window.dispatchEvent(new Event("visibilitychange")));
  await refetched;
}

const sse = (text: string) =>
  `data: ${JSON.stringify({ id: "c1", object: "chat.completion.chunk", created: 1, model: "gpt-a", choices: [{ index: 0, delta: { content: text }, finish_reason: null }] })}\n\ndata: [DONE]\n\n`;

async function switchHeaderTo(page: Page, label: string) {
  await page.getByTestId("zone-switcher").click();
  await page.getByRole("menuitemradio", { name: new RegExp(label) }).click();
}

test("the Playground says that zone B does not allow it, and which zone it still chats in", async ({ page }) => {
  await inZone(page, ZONE);
  // Another zone offers the Playground: only then does the page name this zone's reason (with it off
  // everywhere, the "isn't set up yet" notice replaces it).
  await mockPlayground(page, {
    keys: [KEY_A],
    zones: [
      { id: "default", available: true, reason: null },
      { id: ZONE, available: false, reason: "not_allowed" },
    ],
  });
  await signIn(page, VIEWER, "/playground");
  await expect(page.getByTestId("playground-zone-unavailable")).toContainText(
    new RegExp(`The Playground can't chat in ${LABEL}: the zone does not allow it\\. Still chatting in .+\\.`),
  );
  // The key stays, and the chat header names the zone that gets the requests.
  await expect(page.getByTestId("playground-chat-zone")).toContainText("default", { ignoreCase: true });
  // With no key at all the reason stands alone.
  await mockPlayground(page, { keys: [], zones: [{ id: "default", available: true, reason: null }, { id: ZONE, available: false, reason: "no_key" }] });
  await page.reload();
  const notice = page.getByTestId("playground-zone-unavailable");
  await expect(notice).toContainText(`The Playground can't chat in ${LABEL}: you have no usable key there.`);
  await expect(notice).not.toContainText("Still chatting");
  await expect(notice.getByRole("link", { name: "Create a key in Home" })).toBeVisible();
});

test("switching the header zone switches the key; a zone without a key keeps the key and the conversation", async ({ page }) => {
  const defaultName = (await admin.get<{ items: { id: string; name: string }[] }>("/zones")).items.find((z) => z.id === "default")?.name || "default";
  await mockPlayground(page, {
    keys: [KEY_A, KEY_B],
    zones: [
      { id: "default", available: true, reason: null },
      { id: ZONE, available: true, reason: null },
    ],
  });
  const sent: { key: string; model: string }[] = [];
  await page.route("**/api/v1/playground/v1/chat/completions", (route) => {
    sent.push({ key: route.request().headers()["x-lumewarp-act-as"]!, model: (route.request().postDataJSON() as { model: string }).model });
    return route.fulfill({ status: 200, headers: { "content-type": "text/event-stream", "x-lumewarp-request-id": "req-zone" }, body: sse("ok") });
  });
  await signIn(page, VIEWER, "/playground");
  const picker = page.getByRole("combobox", { name: "Key" });
  await expect(picker).toContainText("pg-key-a");
  // The chat header's zone explains itself to the keyboard as well as the pointer.
  const chatZone = page.getByTestId("playground-chat-zone");
  await page.getByRole("combobox", { name: "Model" }).focus();
  for (let i = 0; i < 10 && !(await chatZone.evaluate((element) => element === document.activeElement)); i++) await page.keyboard.press("Tab");
  await expect(chatZone).toBeFocused();
  await expect(page.getByRole("tooltip", { name: `Requests go through zone ${defaultName}'s Playground gateway` })).toBeVisible();

  await page.getByLabel("Message").fill("Hi");
  await page.getByLabel("Message").press("Enter");
  await expect(page.getByTestId("assistant-text")).toHaveText("ok");
  await expect(page.getByTestId("turn-meta")).toContainText(`Zone${defaultName}`);

  // The header moves to zone B: its key is chosen, and the transcript stays.
  await switchHeaderTo(page, LABEL);
  await expect(picker).toContainText("pg-key-b");
  await expect(page.getByTestId("playground-chat-zone")).toContainText(LABEL);
  await expect(page.getByTestId("turn-user")).toHaveCount(1);
  await expect(page.getByTestId("playground-zone-unavailable")).toHaveCount(0);

  // The earlier reply keeps the zone it was sent through; the new one records zone B.
  await page.getByLabel("Message").fill("Again");
  await page.getByLabel("Message").press("Enter");
  await expect(page.getByTestId("assistant-text")).toHaveCount(2);
  await expect(page.getByTestId("turn-meta").first()).toContainText(`Zone${defaultName}`);
  await expect(page.getByTestId("turn-meta").nth(1)).toContainText(`Zone${LABEL}`);
  // Each request went out as the key shown, and the model was reset to one the new key can call.
  expect(sent).toEqual([
    { key: KEY_A.id, model: "gpt-a" },
    { key: KEY_B.id, model: "gpt-b" },
  ]);

  // Back to the default zone, and the key follows.
  await switchHeaderTo(page, defaultName);
  await expect(picker).toContainText("pg-key-a");
});

test("a header zone without a usable key keeps the key and the conversation, and says why", async ({ page }) => {
  await mockPlayground(page, {
    keys: [KEY_A],
    zones: [
      { id: "default", available: true, reason: null },
      { id: ZONE, available: false, reason: "no_key" },
    ],
  });
  await page.route("**/api/v1/playground/v1/chat/completions", (route) =>
    route.fulfill({ status: 200, headers: { "content-type": "text/event-stream" }, body: sse("ok") }),
  );
  await signIn(page, VIEWER, "/playground");
  await page.getByLabel("Message").fill("Hi");
  await page.getByLabel("Message").press("Enter");
  await expect(page.getByTestId("assistant-text")).toHaveText("ok");

  await switchHeaderTo(page, LABEL);
  const notice = page.getByTestId("playground-zone-unavailable");
  await expect(notice).toContainText(`The Playground can't chat in ${LABEL}: you have no usable key there. Still chatting in`);
  await expect(notice.getByRole("link", { name: "Create a key in Home" })).toBeVisible();
  await expect(page.getByRole("combobox", { name: "Key" })).toContainText("pg-key-a");
  await expect(page.getByTestId("turn-user")).toHaveCount(1);
  await expect(page.getByTestId("assistant-text")).toHaveText("ok");
});

test("each zone's last used key is remembered across a reload", async ({ page }) => {
  const second = PG_KEY("55555555-5555-4555-8555-555555555555", "pg-key-c", ZONE);
  await mockPlayground(page, {
    keys: [KEY_A, KEY_B, second],
    zones: [
      { id: "default", available: true, reason: null },
      { id: ZONE, available: true, reason: null },
    ],
  });
  await signIn(page, VIEWER, "/playground");
  const picker = page.getByRole("combobox", { name: "Key" });
  // Picking a key moves the header to its zone.
  await picker.click();
  await page.getByRole("option", { name: /pg-key-c/ }).click();
  await expect(page.getByTestId("app-header")).toHaveAttribute("data-zone", ZONE);
  await picker.click();
  await page.getByRole("option", { name: /pg-key-a/ }).click();
  await expect(page.getByTestId("app-header")).toHaveAttribute("data-zone", "default");

  await page.reload();
  await expect(picker).toContainText("pg-key-a");
  await switchHeaderTo(page, LABEL);
  await expect(picker).toContainText("pg-key-c");
});

test("a refetch never leaves the chat in another zone unsaid", async ({ page }) => {
  await page.clock.install();
  await mockPlayground(page, {
    keys: [KEY_A],
    zones: [
      { id: "default", available: true, reason: null },
      { id: ZONE, available: false, reason: "no_key" },
    ],
  });
  await signIn(page, VIEWER, "/playground");
  const picker = page.getByRole("combobox", { name: "Key" });
  await expect(picker).toContainText("pg-key-a");
  await switchHeaderTo(page, LABEL);
  const notice = page.getByTestId("playground-zone-unavailable");
  await expect(notice).toContainText("you have no usable key there");

  // Zone B gets a key while the page is open: the chat stays where it is, and the notice says so.
  const both = [
    { id: "default", available: true, reason: null },
    { id: ZONE, available: true, reason: null },
  ];
  await mockPlayground(page, { keys: [KEY_A, KEY_B], zones: both });
  await returnToTab(page);
  await expect(notice).toContainText(new RegExp(`Still chatting in .+\\. Pick a key of ${LABEL} to chat there\\.`));
  await expect(picker).toContainText("pg-key-a");

  // The selected key is gone: the header zone's key takes over instead of an arbitrary or blank one.
  const other = PG_KEY("00000000-0000-4000-8000-000000000001", "pg-key-0", "default");
  await mockPlayground(page, { keys: [other, KEY_B], zones: both });
  await returnToTab(page);
  await expect(picker).toContainText("pg-key-b");
  await expect(page.getByTestId("playground-chat-zone")).toContainText(LABEL);
  await expect(page.getByTestId("playground-chat")).toContainText("gpt-b");
  await expect(notice).toHaveCount(0);
});

test("the key list names the zones that cannot be chosen, with their reasons", async ({ page }) => {
  await mockPlayground(page, {
    keys: [KEY_A],
    zones: [
      { id: "default", available: true, reason: null },
      { id: ZONE, available: false, reason: "no_gateway_url" },
    ],
  });
  await signIn(page, VIEWER, "/playground");
  const picker = page.getByRole("combobox", { name: "Key" });
  await picker.click();
  const group = page.getByTestId("playground-zones-unavailable");
  await expect(group).toContainText("Not available");
  await expect(group).toContainText(LABEL);
  await expect(group).toContainText("no gateway URL");
  const row = page.getByTestId(`playground-unavailable-${ZONE}`);
  await expect(row).toHaveAttribute("aria-disabled", "true");
  await row.click({ force: true });
  // The list stays open: a disabled row is not a choice.
  await expect(group).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(picker).toContainText("pg-key-a");
  await expect(page.getByTestId("app-header")).not.toHaveAttribute("data-zone", ZONE);
});
