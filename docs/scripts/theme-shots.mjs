// Captures light + dark Playwright screenshots of:
//   1. /reference/gateway-api (with one Swagger operation expanded)
//   2. /operations/incident-flow (Mermaid sequence diagram)
//   3. A temporary scratch page exercising <Figure name="_sample">, a missing
//      figure placeholder, and Mermaid semantic node classes (deleted on exit).
//
// Usage:
//   node docs/scripts/theme-shots.mjs [output-dir]
import { spawn } from "node:child_process";
import { existsSync, mkdirSync, rmSync, writeFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const scriptDir = dirname(fileURLToPath(import.meta.url));
const docsDir = resolve(scriptDir, "..");
const repoDir = resolve(docsDir, "..");
const outDir = resolve(
  process.argv[2] ||
    process.env.SHOTS_OUT_DIR ||
    "/home/andyjjrt/codes/github/lumewarp/.omh/runs/20261203-docs-agy-pass/theme",
);
const scratchPath = resolve(docsDir, "_theme-scratch.md");
const port = Number(process.env.DOCS_PORT || 4179);
const baseUrl = `http://127.0.0.1:${port}`;

const SCRATCH_MD = `# Theme scratch

<Figure
  name="_sample"
  caption="Sample figure exercising every kit class and both arrow markers."
  alt="Sample figure showing client, gateway, control plane, store, plugin, external upstream, ok and warn states."
/>

<Figure
  name="not-drawn-yet"
  caption="Missing figure renders a visible placeholder without failing the build."
/>

## Mermaid semantic classes

\`\`\`mermaid
flowchart LR
  C[Client]:::client --> G[Gateway]:::gw
  subgraph Z[Zone: prod]
    G --> P[WASM Plugin]:::plugin
    CP[Control plane]:::cp --> G
    CP --> S[(Postgres)]:::store
    G --> OK[200 OK]:::ok
    P --> W[400 Deny]:::warn
  end
  G --> E[Upstream]:::ext
\`\`\`
`;

async function loadPlaywright() {
  const candidates = [
    resolve(repoDir, "ui/node_modules/@playwright/test/index.mjs"),
    "/home/andyjjrt/codes/github/lumewarp/ui/node_modules/@playwright/test/index.mjs",
  ];
  for (const p of candidates) {
    if (existsSync(p)) {
      const mod = await import(pathToFileURL(p).href);
      return mod.chromium ?? mod.default?.chromium;
    }
  }
  const mod = await import("playwright");
  return mod.chromium;
}

async function waitForServer(url, timeoutMs = 45000) {
  const start = Date.now();
  while (Date.now() - start < timeoutMs) {
    try {
      const res = await fetch(url);
      if (res.ok) return;
    } catch {
      // retry
    }
    await new Promise((r) => setTimeout(r, 300));
  }
  throw new Error(`Timed out waiting for ${url}`);
}

async function setDarkMode(page, dark) {
  const isDark = await page.evaluate(() =>
    document.documentElement.classList.contains("dark"),
  );
  if (isDark === dark) return;
  const toggle = page.locator(".VPSwitchAppearance").first();
  if (await toggle.isVisible()) {
    await toggle.click();
  } else {
    await page.evaluate((wantDark) => {
      document.documentElement.classList.toggle("dark", wantDark);
    }, dark);
  }
  await page.waitForFunction(
    (wantDark) =>
      document.documentElement.classList.contains("dark") === wantDark,
    dark,
  );
  // Allow Mermaid MutationObserver re-render and transitions to settle.
  await page.waitForTimeout(500);
}

mkdirSync(outDir, { recursive: true });
writeFileSync(scratchPath, SCRATCH_MD, "utf8");

const server = spawn(
  "pnpm",
  ["exec", "vitepress", "dev", "--host", "127.0.0.1", "--port", String(port), "--strictPort"],
  { cwd: docsDir, stdio: ["ignore", "pipe", "pipe"] },
);

let serverLogs = "";
server.stdout.on("data", (d) => (serverLogs += d.toString()));
server.stderr.on("data", (d) => (serverLogs += d.toString()));

let browser;
try {
  await waitForServer(`${baseUrl}/`);
  const chromium = await loadPlaywright();
  browser = await chromium.launch();
  const context = await browser.newContext({
    viewport: { width: 1280, height: 900 },
    colorScheme: "light",
  });
  const page = await context.newPage();

  const errors = [];
  page.on("pageerror", (e) => errors.push(`pageerror: ${e.message}`));

  // 1. /reference/gateway-api with one operation expanded
  await page.goto(`${baseUrl}/reference/gateway-api`, { waitUntil: "networkidle" });
  await page.waitForSelector(".swagger-ui .opblock-tag", { timeout: 20000 });
  // docExpansion is "none", so expand the first tag group first if needed.
  const summaryCount = await page.locator(".swagger-ui .opblock-summary").count();
  if (summaryCount === 0) {
    await page.locator(".swagger-ui .opblock-tag").first().click();
  }
  await page.waitForSelector(".swagger-ui .opblock-summary", { timeout: 10000 });
  await page.locator(".swagger-ui .opblock-summary").first().click();
  await page.waitForSelector(".swagger-ui .opblock-body", { timeout: 10000 });
  await page.locator(".swagger-ui .opblock.is-open").first().scrollIntoViewIfNeeded();
  await page.waitForTimeout(300);

  await setDarkMode(page, false);
  await page.screenshot({ path: resolve(outDir, "gateway-api-light.png"), fullPage: false });
  await setDarkMode(page, true);
  await page.screenshot({ path: resolve(outDir, "gateway-api-dark.png"), fullPage: false });

  // 2. /operations/incident-flow (Mermaid)
  await page.goto(`${baseUrl}/operations/incident-flow`, { waitUntil: "networkidle" });
  await page.waitForSelector(".mermaid svg", { timeout: 20000 });
  await page.waitForTimeout(400);

  await setDarkMode(page, false);
  await page.screenshot({ path: resolve(outDir, "incident-flow-light.png"), fullPage: false });
  await setDarkMode(page, true);
  await page.screenshot({ path: resolve(outDir, "incident-flow-dark.png"), fullPage: false });

  // 3. Scratch page (<Figure name="_sample">, missing placeholder, Mermaid classes)
  await page.goto(`${baseUrl}/_theme-scratch`, { waitUntil: "networkidle" });
  await page.waitForSelector(".lw-figure svg", { timeout: 20000 });
  await page.waitForSelector(".mermaid svg", { timeout: 20000 });
  await page.waitForTimeout(400);

  await setDarkMode(page, false);
  await page.screenshot({ path: resolve(outDir, "figure-sample-light.png"), fullPage: true });
  await setDarkMode(page, true);
  await page.screenshot({ path: resolve(outDir, "figure-sample-dark.png"), fullPage: true });

  console.log("Saved screenshots to:", outDir);
  if (errors.length) {
    console.error("Page errors detected:\n" + errors.join("\n"));
    process.exitCode = 1;
  }
} catch (err) {
  console.error(err);
  console.error("VitePress dev output:\n" + serverLogs.slice(-2000));
  process.exitCode = 1;
} finally {
  if (browser) await browser.close();
  server.kill("SIGTERM");
  if (existsSync(scratchPath)) rmSync(scratchPath);
}
