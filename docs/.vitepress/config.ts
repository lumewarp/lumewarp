import { defineConfig } from "vitepress";
import { withMermaid } from "vitepress-plugin-mermaid";

// Sections follow the reader, not the component: someone holding an `lw-` key, a team
// admin and an operator each have their own entry point.
const sidebar = [
  {
    text: "Getting started",
    items: [
      { text: "What Lumewarp is", link: "/guide/" },
      { text: "Concepts", link: "/guide/concepts" },
      { text: "Quick start: standalone gateway", link: "/guide/quickstart-standalone" },
      { text: "Quick start: with the control plane", link: "/guide/quickstart-control-plane" },
    ],
  },
  {
    text: "Calling the gateway",
    items: [
      { text: "Authentication and keys", link: "/using/" },
      { text: "Endpoints", link: "/using/endpoints" },
      { text: "Claude Code", link: "/using/claude-code" },
      { text: "Errors, limits and retries", link: "/using/errors" },
      { text: "MCP <span class=\"VPBadge warning\">Beta</span>", link: "/using/mcp" },
      { text: "A2A <span class=\"VPBadge warning\">Beta</span>", link: "/using/a2a" },
    ],
  },
  {
    text: "Self-service",
    items: [
      { text: "Your keys", link: "/self-service/" },
      { text: "Playground", link: "/self-service/playground" },
      { text: "MCP client", link: "/self-service/mcp-client" },
    ],
  },
  {
    text: "Administration",
    items: [
      { text: "Roles", link: "/admin/" },
      { text: "Zones", link: "/admin/zones" },
      { text: "Orgs, teams and members", link: "/admin/tenancy" },
      { text: "Keys, limits and budgets", link: "/admin/keys-and-limits" },
      { text: "Upstreams, models and aliases", link: "/admin/catalog" },
      { text: "Routers", link: "/admin/routers" },
      { text: "Guardrails", link: "/admin/guardrails" },
      { text: "MCP servers and A2A agents <span class=\"VPBadge warning\">Beta</span>", link: "/admin/mcp-a2a" },
      { text: "Usage and audit", link: "/admin/usage-and-audit" },
      { text: "Requests", link: "/admin/requests" },
      { text: "Incidents", link: "/admin/incidents" },
      { text: "Config versions and gateways", link: "/admin/config-and-gateways" },
    ],
  },
  {
    text: "Operations",
    items: [
      { text: "Deploy", link: "/operations/" },
      { text: "Deploy with Helm", link: "/operations/helm" },
      { text: "Deploy with Docker", link: "/operations/docker" },
      { text: "Deploy with plain manifests", link: "/operations/kubernetes" },
      { text: "Control plane settings", link: "/operations/control-plane" },
      { text: "Gateway settings", link: "/operations/gateway" },
      { text: "Sign-in and authorization", link: "/operations/identity" },
      { text: "Metrics, alerts and tracing", link: "/operations/observability" },
      { text: "Alerts and incidents", link: "/operations/alerts-and-incidents" },
      { text: "Incident flow, end to end", link: "/operations/incident-flow" },
      { text: "Upgrades and limits", link: "/operations/upgrades" },
      { text: "Benchmarks", link: "/operations/benchmarks" },
      { text: "Troubleshooting", link: "/operations/troubleshooting" },
    ],
  },
  {
    text: "Extending",
    items: [
      { text: "Extension points", link: "/extending/" },
      { text: "Gateway plugins (WASM)", link: "/plugins" },
      { text: "Router strategies", link: "/router-strategies" },
      { text: "Control plane plugins (Python)", link: "/extending/python-plugins" },
      { text: "Plugin development skill", link: "/extending/skill" },
    ],
  },
  {
    text: "Reference",
    items: [
      { text: "Control plane API", link: "/reference/control-plane-api" },
      { text: "Gateway API", link: "/reference/gateway-api" },
      { text: "Gateway YAML", link: "/reference/gateway-yaml" },
      { text: "Error codes", link: "/reference/errors" },
      { text: "Metrics", link: "/reference/metrics" },
      { text: "Config stream protocol", link: "/config-protocol" },
    ],
  },
  {
    text: "Internals",
    items: [{ text: "Architecture (中文)", link: "/architecture" }],
  },
];

// Set LUMEWARP_DOCS_BASE to the path the site is served under (GitHub Pages: /lumewarp/).
const base = process.env.LUMEWARP_DOCS_BASE || "/";

const config = defineConfig({
  title: "Lumewarp",
  description: "A fast, manageable LLM gateway for OpenAI-compatible upstreams.",
  base,
  // `head` links are not prefixed with the base, unlike `logo` and markdown images.
  head: [["link", { rel: "icon", type: "image/svg+xml", href: `${base}logo.svg` }]],
  cleanUrls: true,
  lastUpdated: true,
  srcExclude: ["**/node_modules/**"],
  // `pnpm dev` serves mermaid's CommonJS dependencies unbundled unless they are pre-bundled;
  // pnpm keeps them nested, hence the `a > b` paths (the plugin's own bare names do not
  // resolve under pnpm and only log "Failed to resolve dependency").
  vite: {
    optimizeDeps: {
      include: [
        "vitepress-plugin-mermaid > mermaid",
        "vitepress-plugin-mermaid > mermaid > dayjs",
        "vitepress-plugin-mermaid > mermaid > @braintree/sanitize-url",
        "vitepress-plugin-mermaid > mermaid > cytoscape",
        "vitepress-plugin-mermaid > mermaid > cytoscape-cose-bilkent",
      ],
    },
  },
  // One locale for now. A translation becomes a directory (`zh-tw/`) and an entry here.
  locales: {
    root: { label: "English", lang: "en" },
  },
  themeConfig: {
    logo: "/logo.svg",
    nav: [
      { text: "Guide", link: "/guide/" },
      { text: "Administration", link: "/admin/" },
      { text: "Zones", link: "/admin/zones" },
      { text: "Operations", link: "/operations/" },
      { text: "API", link: "/reference/control-plane-api" },
    ],
    sidebar,
    search: { provider: "local" },
    outline: { level: [2, 3] },
    socialLinks: [{ icon: "github", link: "https://github.com/lumewarp/lumewarp" }],
    editLink: {
      pattern: "https://github.com/lumewarp/lumewarp/edit/main/docs/:path",
    },
    footer: { message: "Apache-2.0" },
  },
});

// `withMermaid` renders ```mermaid blocks (architecture, alerts and incident flow) in the browser.
export default withMermaid(config);
