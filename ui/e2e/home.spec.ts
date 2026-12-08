import { expect, test, type Page } from "@playwright/test";

import { Admin, signIn, VIEWER } from "./selfService";

const DOCS_BASE = (process.env.LUMEWARP_DOCS_URL || "https://lumewarp.github.io/lumewarp/").replace(/\/+$/, "");
const REPO_URL = "https://github.com/lumewarp/lumewarp";

/** Connect starts collapsed for someone who already has a key: open it either way. */
async function openConnect(page: Page) {
  const guide = page.getByTestId("connect-guide");
  const toggle = guide.getByRole("button", { name: "Connect" });
  if ((await toggle.getAttribute("aria-expanded")) === "false") await toggle.click();
  await expect(toggle).toHaveAttribute("aria-expanded", "true");
  return guide;
}

test("Home Connect shows one snippet per tab and points at the manual", async ({ page }) => {
  await signIn(page, VIEWER, "/");
  await expect(page.getByRole("heading", { name: "Home", level: 1 })).toBeVisible();
  const guide = await openConnect(page);
  const manual = async (name: string, path: string) =>
    expect(guide.getByRole("link", { name, exact: true })).toHaveAttribute("href", `${DOCS_BASE}/${path}`);

  // OpenAI API (default tab): curl first, Python one click away.
  await expect(guide.getByLabel("OpenAI curl example", { exact: true })).toContainText("/v1/chat/completions");
  await expect(guide.getByRole("button", { name: "Copy OpenAI curl example" })).toBeVisible();
  await expect(guide.getByLabel("OpenAI Python example", { exact: true })).toHaveCount(0);
  await guide.getByRole("tab", { name: "Python" }).click();
  await expect(guide.getByLabel("OpenAI Python example", { exact: true })).toContainText('base_url="https://<your-gateway>/v1"');
  await manual("Authentication and keys", "using/");
  await manual("Endpoints", "using/endpoints");
  await manual("Error codes", "using/errors");
  await manual("Playground", "self-service/playground");

  // Anthropic & Claude Code: Claude Code's base URL has no /v1.
  await guide.getByRole("tab", { name: "Anthropic & Claude Code" }).click();
  const env = guide.getByLabel("Claude Code environment variables", { exact: true });
  await expect(env).toContainText("ANTHROPIC_BASE_URL=https://<your-gateway>");
  await expect(env).not.toContainText("ANTHROPIC_BASE_URL=https://<your-gateway>/v1");
  await guide.getByRole("tab", { name: "Messages API" }).click();
  await expect(guide.getByLabel("Anthropic Messages curl example", { exact: true })).toContainText("anthropic-version: 2023-06-01");
  await manual("Claude Code", "using/claude-code");
  await manual("Anthropic Messages API", "using/anthropic-messages");

  // MCP (Beta)
  await guide.getByRole("tab", { name: /^MCP/ }).click();
  await expect(guide.getByLabel("Gateway MCP command", { exact: true })).toContainText("X-Lumewarp-Key: <YOUR_KEY>");
  await manual("MCP gateway", "using/mcp");

  // A2A (Beta)
  await guide.getByRole("tab", { name: /^A2A/ }).click();
  const a2a = guide.getByLabel("A2A send message curl example", { exact: true });
  await expect(a2a).toContainText("X-Lumewarp-Key: <YOUR_KEY>");
  await expect(a2a).toContainText("A2A-Version: 1.0");
  await manual("A2A gateway", "using/a2a");

  // Lumewarp MCP: the control plane's own origin and a personal access token.
  await guide.getByRole("tab", { name: "Lumewarp MCP" }).click();
  const origin = new URL(page.url()).origin;
  const cp = guide.getByLabel("Lumewarp MCP Claude Code command", { exact: true });
  await expect(cp).toContainText(`${origin}/mcp`);
  await expect(cp).toContainText("Authorization: Bearer <TOKEN>");
  await manual("Control-plane MCP client", "self-service/mcp-client");
  await guide.getByRole("link", { name: "Personal access tokens" }).click();
  await expect(page).toHaveURL(/\/tokens$/);
});

test("version links on Login, sidebar footer and account menu point to the GitHub release", async ({ page, request }) => {
  const sessionRes = await request.get("/api/v1/session");
  expect(sessionRes.status()).toBe(200);
  const { version } = (await sessionRes.json()) as { version: string };
  expect(version).toMatch(/^\d+\.\d+\.\d+/);
  const expectedHref = `${REPO_URL}/releases/tag/v${version}`;

  // Login page
  await page.goto("/login");
  const loginVersion = page.getByTestId("login-version-link");
  await expect(loginVersion).toBeVisible();
  await expect(loginVersion).toHaveText(`v${version}`);
  await expect(loginVersion).toHaveAttribute("href", expectedHref);

  // Signed-in sidebar footer + account menu
  await signIn(page, VIEWER, "/");
  const sidebarVersion = page.getByTestId("sidebar-version-link");
  await expect(sidebarVersion).toBeVisible();
  await expect(sidebarVersion).toContainText(`v${version}`);
  await expect(sidebarVersion).toHaveAttribute("href", expectedHref);

  await page.getByTestId("principal").click();
  const accountVersion = page.getByTestId("account-version-link");
  await expect(accountVersion).toBeVisible();
  await expect(accountVersion).toContainText(`Lumewarp v${version}`);
  await expect(accountVersion).toHaveAttribute("href", expectedHref);
  await page.keyboard.press("Escape");
});

test("zone gateway_public_url updates Home connect snippets and falls back to placeholder when cleared", async ({
  page,
  request,
}) => {
  const admin = await Admin.login(request);
  const zones = await admin.get<{ items: { id: string; is_default: boolean; gateway_public_url: string | null }[] }>("/zones");
  const def = zones.items.find((z) => z.is_default) ?? zones.items[0];
  expect(def).toBeTruthy();

  const patchZone = async (url: string | null) => {
    const res = await request.patch(`/api/v1/zones/${def.id}`, {
      headers: admin.headers,
      data: { gateway_public_url: url },
    });
    expect(res.status(), await res.text()).toBe(200);
  };

  try {
    await patchZone("https://llm.example.test/");
    await signIn(page, VIEWER, "/");
    const guide = await openConnect(page);
    await expect(guide.getByTestId("connect-gateway-note")).toContainText("https://llm.example.test");
    await expect(guide.getByLabel("OpenAI curl example", { exact: true })).toContainText(
      "https://llm.example.test/v1/chat/completions",
    );
    await guide.getByRole("tab", { name: "Python" }).click();
    await expect(guide.getByLabel("OpenAI Python example", { exact: true })).toContainText(
      'base_url="https://llm.example.test/v1"',
    );

    await patchZone(null);
    await page.reload();
    await openConnect(page);
    await expect(guide.getByTestId("connect-gateway-note")).toContainText("No public gateway URL is set for this zone");
    await expect(guide.getByLabel("OpenAI curl example", { exact: true })).toContainText(
      "https://<your-gateway>/v1/chat/completions",
    );
  } finally {
    await patchZone(def.gateway_public_url);
  }
});
