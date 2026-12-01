import { expect, test, type APIRequestContext } from "@playwright/test";

import { createModel } from "./catalog-helpers";
import { deleteTeams, moreFilters, pick } from "./helpers";
import { Admin, rowOf } from "./selfService";

/*
 * Guardrails against the real control plane: an installation admin creates and edits one on its page (the
 * plugin is serve.py's `pii_redact`, an `llm-middleware` both connected gateways report), binds it to a team
 * and to a model from their pages, and a binding that takes a request over four guardrails shows the 409
 * inline. The Requests filter finds serve.py's one request a guardrail rewrote. Everything the spec makes is
 * gr-prefixed and removed afterwards (the e2e database is shared).
 */

let admin: Admin;

type Row = { id: string; name: string };

async function cleanup(request: APIRequestContext) {
  // Guardrails first: deleting one removes its bindings, so the teams and models below go cleanly.
  for (const path of ["/guardrails", "/models", "/upstreams"]) {
    const rows = await admin.get<{ items: Row[] }>(`${path}?limit=200`);
    for (const row of rows.items.filter((item) => item.name.startsWith("gr"))) {
      const response = await request.delete(`/api/v1${path}/${row.id}`, { headers: admin.headers });
      expect(response.status(), `delete ${path} ${row.name}: ${await response.text()}`).toBe(204);
    }
  }
  await deleteTeams(request, admin.headers, "gr-");
}

test.beforeEach(async ({ request }) => {
  admin = await Admin.login(request);
  await cleanup(request);
});

test.afterEach(async ({ request }) => {
  await cleanup(request);
});

const guardrailBody = (name: string) => ({ name, plugin: "pii_redact", params: { action: "redact" } });

test("create, edit and bind a guardrail; the fifth guardrail of a request is refused inline", async ({ page, request }) => {
  await page.context().addCookies((await request.storageState()).cookies);

  // 1. Create on the Guardrails page, reached from the Routing group.
  await page.goto("/");
  await page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: "Guardrails", exact: true }).click();
  await expect(page.getByRole("heading", { name: "Guardrails", level: 1 })).toBeVisible();
  await page.getByRole("button", { name: "New guardrail" }).click();
  await page.getByLabel("Name", { exact: true }).fill("gr-pii");
  await pick(page, "Mode", "Monitor");
  await pick(page, "Plugin", "PII redact");
  await pick(page, "Action", "deny");
  await page.getByRole("button", { name: "Create" }).click();
  const row = rowOf(page, "gr-pii");
  await expect(row).toContainText("Monitor");
  await expect(row).toContainText("pii_redact");
  await expect(row).toContainText("Fail closed");
  const listed = await admin.get<{ items: (Row & { mode: string; on_error: string; max_body_bytes: number; plugin: { plugin: string; params: object } })[] }>("/guardrails?limit=200");
  const created = listed.items.find((g) => g.name === "gr-pii")!;
  expect(created).toMatchObject({ mode: "monitor", on_error: "fail_closed", max_body_bytes: 4 * 1024 * 1024, plugin: { plugin: "pii_redact", params: { action: "deny" } } });

  // 2. Edit: enforce, fail open, a smaller body cap.
  await row.getByRole("link", { name: "gr-pii" }).click();
  await expect(page.getByRole("heading", { name: "gr-pii", level: 1 })).toBeVisible();
  await expect(page.getByText("Not attached anywhere.")).toBeVisible();
  await pick(page, "Mode", "Enforce");
  await pick(page, "On error", "Fail open");
  await page.getByLabel("Max body (bytes)").fill("1048576");
  await expect(page.getByText("1 MiB")).toBeVisible();
  await page.getByRole("button", { name: "Save" }).click();
  await expect(page.getByRole("heading", { name: "Guardrails", level: 1 })).toBeVisible();
  await expect(rowOf(page, "gr-pii")).toContainText("Enforce");
  await expect(rowOf(page, "gr-pii")).toContainText("Fail open");
  const edited = await admin.get<{ mode: string; on_error: string; max_body_bytes: number }>(`/guardrails/${created.id}`);
  expect(edited).toMatchObject({ mode: "enforce", on_error: "fail_open", max_body_bytes: 1048576 });

  // 3. Bind to a team from its Settings tab. A key in the team makes the team's list count toward the cap.
  const org = await admin.orgId();
  const team = await admin.post<Row>("/teams", { name: "gr-team", org_id: org });
  const account = await admin.post<Row>(`/teams/${team.id}/service-accounts`, { name: "gr-bot" });
  await admin.post(`/teams/${team.id}/keys`, { name: "gr-key", service_account_id: account.id });
  await page.goto(`/teams/${team.id}`);
  await page.getByRole("tab", { name: "Settings" }).click();
  const teamBindings = page.getByTestId("team-guardrails");
  // The list writes each change at once and shows it once the server answered: click, then wait for it.
  await teamBindings.getByRole("checkbox", { name: "gr-pii" }).click();
  await expect(teamBindings.getByRole("checkbox", { name: "gr-pii" })).toBeChecked();
  await expect(teamBindings.getByText("1 of 4")).toBeVisible();
  const zone = (await admin.get<{ items: { id: string; is_default: boolean }[] }>("/zones")).items.find((z) => z.is_default)!.id;
  const teamBound = await admin.get<{ items: Row[] }>(`/guardrail-attachments?zone=${zone}&team_id=${team.id}`);
  expect(teamBound.items.map((g) => g.name)).toEqual(["gr-pii"]);

  // 4. Bind to a model from its edit page.
  const upstream = await admin.post<Row>("/upstreams", { name: "gr-up", kind: "vllm", base_url: "http://127.0.0.1:9/v1" });
  const model = await createModel(request, admin.headers, { name: "gr/m", upstream_id: upstream.id, upstream_model: "m", model_type: "llm" });
  await page.goto(`/models/${model.id}`);
  const modelBindings = page.getByTestId("guardrail-bindings");
  await modelBindings.getByRole("checkbox", { name: "gr-pii" }).click();
  await expect(modelBindings.getByRole("checkbox", { name: "gr-pii" })).toBeChecked();
  await expect(modelBindings.getByText("1 of 4")).toBeVisible();
  const modelBound = await admin.get<{ items: Row[] }>(`/guardrail-attachments?zone=${zone}&name_id=${model.id}`);
  expect(modelBound.items.map((g) => g.name)).toEqual(["gr-pii"]);

  // 5. The team's key runs 1 and the model 3 more: a fifth is a 409 `guardrail_limit`, shown under the list.
  const extra: Row[] = [];
  for (const name of ["gr-b", "gr-c", "gr-d"]) extra.push(await admin.post<Row>("/guardrails", guardrailBody(name)));
  for (const g of extra.slice(0, 2)) await admin.post(`/guardrails/${g.id}/attachments`, { zone, name_id: model.id });
  await page.reload();
  await expect(modelBindings.getByText("3 of 4")).toBeVisible();
  await modelBindings.getByRole("checkbox", { name: "gr-d" }).click();
  await expect(page.getByTestId("guardrail-bindings-error")).toBeVisible();
  await expect(modelBindings.getByRole("checkbox", { name: "gr-d" })).not.toBeChecked();
  const afterRefusal = await admin.get<{ items: Row[] }>(`/guardrail-attachments?zone=${zone}&name_id=${model.id}`);
  expect(afterRefusal.items.map((g) => g.name)).toEqual(["gr-b", "gr-c", "gr-pii"]);

  // 6. The guardrail page lists its two bindings and removes one.
  await page.goto(`/guardrails/${created.id}`);
  const attachments = page.getByRole("table").filter({ hasText: "Scope" });
  await expect(rowOf(attachments, "gr-team")).toContainText("Team");
  await expect(rowOf(attachments, "gr/m")).toContainText("Model");
  await rowOf(attachments, "gr-team").getByRole("button", { name: "Remove" }).click();
  // Wait for the DELETE itself: the row can leave the table (a refetch) before the request lands.
  const detached = page.waitForResponse((r) => r.request().method() === "DELETE" && r.url().includes(`/guardrails/${created.id}/attachments/`));
  await page.getByRole("alertdialog").getByRole("button", { name: /Remove|Confirm|Delete/ }).click();
  expect((await detached).status()).toBe(204);
  await expect(rowOf(attachments, "gr-team")).toHaveCount(0);
  const teamAfter = await admin.get<{ items: Row[] }>(`/guardrail-attachments?zone=${zone}&team_id=${team.id}`);
  expect(teamAfter.items).toEqual([]);
});

test("a key's guardrails show in its edit dialog for the team admin", async ({ page, request }) => {
  await page.context().addCookies((await request.storageState()).cookies);
  const g = await admin.post<Row>("/guardrails", guardrailBody("gr-key-guard"));
  const org = await admin.orgId();
  const team = await admin.post<Row>("/teams", { name: "gr-keys", org_id: org });
  const account = await admin.post<Row>(`/teams/${team.id}/service-accounts`, { name: "gr-bot" });
  const created = await admin.post<{ key: Row & { zone: string } }>(`/teams/${team.id}/keys`, { name: "gr-svc", service_account_id: account.id });
  await admin.post(`/guardrails/${g.id}/attachments`, { zone: created.key.zone, key_id: created.key.id });
  const keys = await admin.get<{ items: (Row & { guardrails: string[] })[] }>(`/teams/${team.id}/keys?zone=${created.key.zone}`);
  expect(keys.items.find((k) => k.id === created.key.id)?.guardrails).toEqual(["gr-key-guard"]);

  await page.goto(`/teams/${team.id}`);
  await page.getByRole("tab", { name: "Keys" }).click();
  await rowOf(page, "gr-svc").getByRole("button", { name: "Edit" }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByTestId("guardrail-bindings").getByRole("checkbox", { name: "gr-key-guard" })).toBeChecked();
});

test("the Requests page filters on a guardrail action and shows the guardrail", async ({ page, request }) => {
  await page.context().addCookies((await request.storageState()).cookies);
  await page.goto("/requests");
  await expect(page.getByRole("heading", { name: "Requests", level: 1 })).toBeVisible();
  await moreFilters(page);
  const response = page.waitForResponse((r) => new URL(r.url()).pathname === "/api/v1/requests" && new URL(r.url()).searchParams.get("guardrail") === "rewritten");
  await pick(page, "Guardrail", "Rewritten");
  const filtered = await response;
  expect(filtered.ok()).toBe(true);
  expect(((await filtered.json()) as { items: { guardrail_action: string }[] }).items.every((item) => item.guardrail_action === "rewritten")).toBe(true);
  await page.keyboard.press("Escape");
  const rows = page.getByRole("table").getByRole("row").filter({ hasText: "e2e-pii" });
  await expect(rows.first()).toContainText("Rewritten");

  await rows.first().getByTestId("request-requested").click();
  const detail = page.getByTestId("request-detail");
  await expect(detail.getByTestId("request-detail-guardrail")).toHaveText("e2e-pii");
  await expect(detail.getByTestId("request-detail-guardrail-action")).toHaveText("Rewritten");
});
