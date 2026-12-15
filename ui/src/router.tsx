import { createRootRoute, createRoute, createRouter, Outlet, redirect, useParams } from "@tanstack/react-router";
import { lazy, Suspense, type ReactNode } from "react";

import { api } from "./api";
import { getCsrfToken } from "./auth";
import { Layout } from "./components/Layout";
import { type Access } from "./hooks";
import { requestsSearch } from "./lib/requests";
import { PageBoundary, PageLoading, RequireAccess, RequireOrgRead, RequireTeamRead } from "./pages/Access";
import { Home } from "./pages/Home";
import { Login } from "./pages/Login";
import { Usage } from "./pages/Usage";

/*
 * The screens nobody needs on arrival are their own chunks. A visitor lands on Login or Home, so
 * an admin page's code is downloaded when its route is opened and not before — and a caller without the right
 * to see it never mounts the page at all, so the chunk is never requested (the guard wraps the lazy element).
 */
const RoutersPage = lazy(() => import("./pages/Routers").then((module) => ({ default: module.Routers })));
const UpstreamsPage = lazy(() => import("./pages/Upstreams").then((module) => ({ default: module.Upstreams })));
const ModelsPage = lazy(() => import("./pages/Models").then((module) => ({ default: module.Models })));
const ModelEditPage = lazy(() => import("./pages/ModelEdit").then((module) => ({ default: module.ModelEdit })));
const UpstreamEditPage = lazy(() => import("./pages/UpstreamEdit").then((module) => ({ default: module.UpstreamEdit })));
const AliasEditPage = lazy(() => import("./pages/AliasEdit").then((module) => ({ default: module.AliasEdit })));
const RouterEditPage = lazy(() => import("./pages/RouterEdit").then((module) => ({ default: module.RouterEdit })));
const AliasesPage = lazy(() => import("./pages/Aliases").then((module) => ({ default: module.Aliases })));
const GatewaysPage = lazy(() => import("./pages/Gateways").then((module) => ({ default: module.Gateways })));
const ConfigPage = lazy(() => import("./pages/Config").then((module) => ({ default: module.Config })));
const UsersPage = lazy(() => import("./pages/Users").then((module) => ({ default: module.Users })));
const AuditPage = lazy(() => import("./pages/Audit").then((module) => ({ default: module.Audit })));
const RequestsPage = lazy(() => import("./pages/Requests").then((module) => ({ default: module.Requests })));
const TeamsPage = lazy(() => import("./pages/Teams").then((module) => ({ default: module.Teams })));
const ModelGroupsPage = lazy(() => import("./pages/ModelGroups").then((module) => ({ default: module.ModelGroups })));
const ModelGroupEditPage = lazy(() => import("./pages/ModelGroupEdit").then((module) => ({ default: module.ModelGroupEdit })));
const GuardrailsPage = lazy(() => import("./pages/Guardrails").then((module) => ({ default: module.Guardrails })));
const GuardrailEditPage = lazy(() => import("./pages/GuardrailEdit").then((module) => ({ default: module.GuardrailEdit })));
const OrgsPage = lazy(() => import("./pages/Orgs").then((module) => ({ default: module.Orgs })));
const OrgDetailPage = lazy(() => import("./pages/Orgs").then((module) => ({ default: module.OrgDetail })));
const PlaygroundPage = lazy(() => import("./pages/Playground").then((module) => ({ default: module.Playground })));
const TeamDetailPage = lazy(() => import("./pages/TeamDetail").then((module) => ({ default: module.TeamDetail })));
const McpServersPage = lazy(() => import("./pages/McpServers").then((module) => ({ default: module.McpServers })));
const McpServerEditPage = lazy(() => import("./pages/McpServerEdit").then((module) => ({ default: module.McpServerEdit })));
const PluginsPage = lazy(() => import("./pages/Plugins").then((module) => ({ default: module.Plugins })));
const ZonesPage = lazy(() => import("./pages/Zones").then((module) => ({ default: module.Zones })));
const A2aAgentsPage = lazy(() => import("./pages/A2aAgents").then((module) => ({ default: module.A2aAgents })));
const IncidentsPage = lazy(() => import("./pages/Incidents").then((module) => ({ default: module.Incidents })));
const IncidentDetailPage = lazy(() => import("./pages/IncidentDetail").then((module) => ({ default: module.IncidentDetail })));
const TokensPage = lazy(() => import("./pages/Tokens").then((module) => ({ default: module.Tokens })));
const A2aAgentEditPage = lazy(() => import("./pages/A2aAgentEdit").then((module) => ({ default: module.A2aAgentEdit })));

/** A chunk in flight shows the shell's loading line; a chunk that fails shows its own error, not a blank page. */
function suspended(Page: () => ReactNode) {
  return function SuspendedPage() {
    return (
      <PageBoundary>
        <Suspense fallback={<PageLoading />}>
          <Page />
        </Suspense>
      </PageBoundary>
    );
  };
}

const rootRoute = createRootRoute({ component: Outlet });

const loginRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: "/login",
  component: Login,
});

const appRoute = createRoute({
  getParentRoute: () => rootRoute,
  id: "app",
  beforeLoad: async ({ location }) => {
    // A cookie session already discovered in this page load has its CSRF token in memory.
    if (getCsrfToken()) return;
    const session = await api.session();
    if (!session.authenticated) {
      throw redirect({ to: "/login", search: { next: location.href } });
    }
  },
  component: Layout,
});

/** Redirect legacy `/my-keys` and `/settings` bookmarks to Home, preserving search and hash. */
const redirectHome = (path: string) =>
  createRoute({
    getParentRoute: () => appRoute,
    path,
    beforeLoad: ({ location }) => {
      throw redirect({
        to: "/",
        search: location.search,
        hash: location.hash || undefined,
        replace: true,
      });
    },
  });

/** The guard renders the page (and so fetches its chunk) only when the caller may see it. */
function guarded(Page: () => ReactNode, need: Access) {
  const Page1 = suspended(Page);
  function GuardedPage() {
    return (
      <RequireAccess need={need}>
        <Page1 />
      </RequireAccess>
    );
  }
  return GuardedPage;
}

const page = <P extends string>(path: P, component: () => ReactNode, need?: Access) =>
  createRoute({
    getParentRoute: () => appRoute,
    path,
    component: need ? guarded(component, need) : component,
  });

const SuspendedTeamDetail = suspended(() => <TeamDetailPage />);

function TeamDetailRoute() {
  const { teamId } = useParams({ strict: false }) as { teamId: string };
  return (
    <RequireTeamRead key={teamId} teamId={teamId}>
      <SuspendedTeamDetail />
    </RequireTeamRead>
  );
}

const teamDetailRoute = createRoute({
  getParentRoute: () => appRoute,
  path: "/teams/$teamId",
  component: TeamDetailRoute,
});

const requestsRoute = createRoute({
  getParentRoute: () => appRoute,
  path: "/requests",
  validateSearch: requestsSearch,
  component: suspended(() => <RequestsPage />),
});

const SuspendedOrgDetail = suspended(() => <OrgDetailPage />);

function OrgDetailRoute() {
  const { orgId } = useParams({ strict: false }) as { orgId: string };
  return (
    <RequireOrgRead key={orgId} orgId={orgId}>
      <SuspendedOrgDetail />
    </RequireOrgRead>
  );
}

const orgDetailRoute = createRoute({
  getParentRoute: () => appRoute,
  path: "/orgs/$orgId",
  component: OrgDetailRoute,
});

/** Manage zones: reached from the header's zone menu, no sidebar entry. */
const zonesRoute = createRoute({
  getParentRoute: () => appRoute,
  path: "/zones",
  component: guarded(() => <ZonesPage />, "installationAdmin"),
});

const routeTree = rootRoute.addChildren([
  loginRoute,
  appRoute.addChildren([
    page("/", Home),
    redirectHome("/my-keys"),
    page("/playground", () => <PlaygroundPage />),
    page("/tokens", suspended(() => <TokensPage />)),
    page("/orgs", () => <OrgsPage />, "orgAdmin"),
    orgDetailRoute,
    page("/teams", () => <TeamsPage />, "teamAdmin"),
    teamDetailRoute,
    page("/users", () => <UsersPage />, "installationAdmin"),
    page("/routers", () => <RoutersPage />, "installationAdmin"),
    page("/routers/new", () => <RouterEditPage />, "installationAdmin"),
    page("/routers/$routerId", () => <RouterEditPage />, "installationAdmin"),
    page("/models", () => <ModelsPage />, "installationAdmin"),
    page("/models/new", () => <ModelEditPage />, "installationAdmin"),
    page("/models/$modelId", () => <ModelEditPage />, "installationAdmin"),
    page("/aliases", () => <AliasesPage />, "installationAdmin"),
    page("/aliases/new", () => <AliasEditPage />, "installationAdmin"),
    page("/aliases/$aliasId", () => <AliasEditPage />, "installationAdmin"),
    page("/model-groups", () => <ModelGroupsPage />, "installationAdmin"),
    page("/model-groups/new", () => <ModelGroupEditPage />, "installationAdmin"),
    page("/model-groups/$groupId", () => <ModelGroupEditPage />, "installationAdmin"),
    page("/guardrails", () => <GuardrailsPage />, "installationAdmin"),
    page("/guardrails/new", () => <GuardrailEditPage />, "installationAdmin"),
    page("/guardrails/$guardrailId", () => <GuardrailEditPage />, "installationAdmin"),
    page("/upstreams", () => <UpstreamsPage />, "installationAdmin"),
    page("/upstreams/new", () => <UpstreamEditPage />, "installationAdmin"),
    page("/upstreams/$upstreamId", () => <UpstreamEditPage />, "installationAdmin"),
    page("/mcp-servers", () => <McpServersPage />, "installationAdmin"),
    page("/mcp-servers/new", () => <McpServerEditPage />, "installationAdmin"),
    page("/mcp-servers/$serverId", () => <McpServerEditPage />, "installationAdmin"),
    page("/plugins", () => <PluginsPage />, "installationAdmin"),
    page("/a2a-agents", () => <A2aAgentsPage />, "installationAdmin"),
    page("/a2a-agents/new", () => <A2aAgentEditPage />, "installationAdmin"),
    page("/a2a-agents/$id", () => <A2aAgentEditPage />, "installationAdmin"),
    page("/usage", Usage),
    requestsRoute,
    page("/incidents", () => <IncidentsPage />, "installationAdmin"),
    page("/incidents/$incidentId", () => <IncidentDetailPage />, "installationAdmin"),
    page("/audit", () => <AuditPage />, "teamAdmin"),
    zonesRoute,
    page("/gateways", () => <GatewaysPage />, "installationAdmin"),
    page("/config", () => <ConfigPage />, "installationAdmin"),
    redirectHome("/settings"),
  ]),
]);

export const router = createRouter({ routeTree });

declare module "@tanstack/react-router" {
  interface Register {
    router: typeof router;
  }
}
