import createClient from "openapi-fetch";
import { getCsrfToken, handleUnauthorized, setCsrfToken } from "../auth";
import { ApiError, fieldOf } from "./errors";
import type { components, paths } from "./schema";

export { ApiError } from "./errors";

export type Schemas = components["schemas"];
/** The whole team, including its policy: team admins and installation admins only. */
export type Team = Schemas["TeamOut"];
/** What every team member may read: id, name, timestamps and the member key limits. */
export type TeamBasic = Schemas["TeamBasicOut"];
export type TeamAny = Team | TeamBasic;
/** Whether the server sent the team policy: true for team admins and above. */
export const hasPolicy = (team: TeamAny): team is Team => "model_access" in team;
export type Key = Schemas["KeyOut"];
export type Member = Schemas["MemberOut"];
export type ServiceAccount = Schemas["ServiceAccountOut"];
export type Zone = Schemas["ZoneOut"];
export type ZoneLimitsOut = Schemas["ZoneLimitsOut"];
export type ZoneMemberDefaultsOut = Schemas["ZoneMemberDefaultsOut"];
export type Upstream = Schemas["UpstreamOut"];
export type UpstreamTest = Schemas["UpstreamTestOut"];
export type ModelTest = Schemas["ModelTestOut"];
export type Model = Schemas["ModelOut"];
export type Router = Schemas["RouterOut"];
export type A2aAgent = Schemas["A2aAgentOut"];
export type Alias = Schemas["AliasOut"];
export type ModelGroup = Schemas["ModelGroupOut"];
export type Guardrail = Schemas["GuardrailOut"];
export type GuardrailAttachment = Schemas["GuardrailAttachmentOut"];
/** Exactly one scope a guardrail is bound to, as `POST .../attachments` and `GET /guardrail-attachments` take it. */
export type GuardrailScope = { org_id: string } | { team_id: string } | { key_id: string } | { name_id: string };
/** A gateway plugin of any kind; its title, description and schema are untrusted gateway data. */
export type Plugin = Schemas["PluginOut"];
export type PluginKind = Schemas["PluginKind"];
/** One gateway process and the token its latest Hello used. */
export type Gateway = Schemas["GatewayOut"];
export type McpServer = Schemas["McpServerOut"];
export type McpDefinition = Schemas["McpDefinitionOut"];
export type McpDefinitionState = Schemas["McpDefinitionState"];
export type McpDiscover = Schemas["McpDiscoverOut"];
export type CatalogEntry = Schemas["CatalogEntryOut"];
export type CatalogKind = Schemas["CatalogKind"];
export type UsageRow = Schemas["UsageRowOut"];
export type UsageTotals = Schemas["UsageTotalsOut"];
export type RequestRow = Schemas["RequestOut"];
export type StatusItem = Schemas["StatusItemOut"];
export type Incident = Schemas["IncidentOut"];
export type IncidentDetail = Schemas["IncidentDetailOut"];
export type LeaderboardRow = Schemas["UsageLeaderboardRowOut"];
export type RequestOutcome = Schemas["RequestOutcome"];
export type TrafficKind = Schemas["TrafficKind"];
export type User = Schemas["UserOut"];
export type Me = Schemas["MeOut"];
export type Org = Schemas["OrgOut"];
export type OrgAdmin = Schemas["OrgAdminOut"];
export type InstallationAdmin = Schemas["InstallationAdminOut"];
export type OrgUsage = Schemas["OrgUsageOut"];
export type ModelAccess = Schemas["ModelAccess"];
/** One MCP server a policy level grants, and either every tool or the named ones. */
export type McpGrant = Schemas["McpGrantIn"];
export type PolicyOut = Pick<
  Team,
  | "model_access"
  | "allowed_models"
  | "allowed_groups"
  | "mcp_access"
  | "mcp_servers"
  | "a2a_access"
  | "a2a_agents"
  | "rpm_limit"
  | "tpm_limit"
  | "budget_nano_usd"
>;

export const client = createClient<paths>({ baseUrl: "", credentials: "same-origin" });

client.use({
  onRequest({ request }) {
    request.headers.delete("Authorization");
    if (["POST", "PUT", "PATCH", "DELETE"].includes(request.method.toUpperCase())) {
      const csrfToken = getCsrfToken();
      if (csrfToken) request.headers.set("X-Lumewarp-CSRF", csrfToken);
    }
    return request;
  },
});

type Result<T> = { data?: T; error?: unknown; response: Response };

/** Resolve to the response body or throw an ApiError built from the `{error:{code,message}}` envelope. */
export async function unwrap<T>(p: Promise<Result<T>>): Promise<T> {
  const { data, error, response } = await p;
  if (response.ok) return data as T;
  if (response.status === 401) handleUnauthorized();
  const env = (error as { error?: { code?: string; message?: string } } | undefined)?.error;
  if (response.status === 403 && env?.code === "csrf_failed") {
    await api.session().catch(() => undefined);
  }
  const message = env?.message ?? `HTTP ${response.status}`;
  const retryAfter = Number(response.headers.get("Retry-After"));
  throw new ApiError(
    response.status,
    message,
    env?.code,
    response.status === 422 ? fieldOf(message) : undefined,
    Number.isFinite(retryAfter) && retryAfter > 0 ? retryAfter : undefined,
  );
}

interface Page<T> {
  items: T[];
  next_cursor?: string | null;
}

/** Follow `next_cursor` until the list is exhausted (admin lists are small). */
export async function listAll<T>(fetchPage: (cursor: string | undefined) => Promise<Page<T>>): Promise<T[]> {
  const out: T[] = [];
  let cursor: string | undefined;
  do {
    const page = await fetchPage(cursor);
    out.push(...page.items);
    cursor = page.next_cursor ?? undefined;
  } while (cursor);
  return out;
}

export type UsageQuery = NonNullable<paths["/api/v1/usage"]["get"]["parameters"]["query"]>;
export type LeaderboardQuery = NonNullable<paths["/api/v1/usage/leaderboard"]["get"]["parameters"]["query"]>;
export type IncidentsQuery = NonNullable<paths["/api/v1/incidents"]["get"]["parameters"]["query"]>;
export type RequestsQuery = NonNullable<paths["/api/v1/requests"]["get"]["parameters"]["query"]>;

const q = (cursor: string | undefined) => ({ limit: 200, cursor });

export const api = {
  session: async () => {
    const session = await unwrap(client.GET("/api/v1/session"));
    setCsrfToken(session.authenticated ? (session.csrf_token ?? null) : null);
    return session;
  },
  logoutSession: () => unwrap(client.POST("/api/v1/session/logout")),

  me: () => unwrap(client.GET("/api/v1/users/me")),
  playground: () => unwrap(client.GET("/api/v1/playground")),

  orgs: () => listAll((c) => unwrap(client.GET("/api/v1/orgs", { params: { query: q(c) } }))),
  org: (id: string) => unwrap(client.GET("/api/v1/orgs/{org_id}", { params: { path: { org_id: id } } })),
  createOrg: (body: Schemas["OrgCreate"]) => unwrap(client.POST("/api/v1/orgs", { body })),
  updateOrg: (id: string, body: Schemas["OrgUpdate"]) =>
    unwrap(client.PATCH("/api/v1/orgs/{org_id}", { params: { path: { org_id: id } }, body })),
  deleteOrg: (id: string) => unwrap(client.DELETE("/api/v1/orgs/{org_id}", { params: { path: { org_id: id } } })),
  orgAdmins: (orgId: string) =>
    listAll((c) => unwrap(client.GET("/api/v1/orgs/{org_id}/admins", { params: { path: { org_id: orgId }, query: q(c) } }))),
  putOrgAdmin: (orgId: string, userId: string) =>
    unwrap(client.PUT("/api/v1/orgs/{org_id}/admins/{user_id}", { params: { path: { org_id: orgId, user_id: userId } } })),
  deleteOrgAdmin: (orgId: string, userId: string) =>
    unwrap(client.DELETE("/api/v1/orgs/{org_id}/admins/{user_id}", { params: { path: { org_id: orgId, user_id: userId } } })),
  installationAdmins: () =>
    listAll((c) => unwrap(client.GET("/api/v1/installation-admins", { params: { query: q(c) } }))),
  assignInstallationAdmin: (userId: string) =>
    unwrap(client.PUT("/api/v1/installation-admins/{user_id}", { params: { path: { user_id: userId } }, body: { role: "admin" } })),
  removeInstallationAdmin: (userId: string) =>
    unwrap(client.DELETE("/api/v1/installation-admins/{user_id}", { params: { path: { user_id: userId } } })),
  transferProxyAdmin: (userId: string) =>
    unwrap(client.POST("/api/v1/installation-admins/transfer", { body: { user_id: userId } })),
  orgUsage: (orgId: string, zone?: string) =>
    unwrap(client.GET("/api/v1/orgs/{org_id}/usage", { params: { path: { org_id: orgId }, query: { ...(zone ? { zone } : {}) } } })),

  teams: () => listAll((c) => unwrap(client.GET("/api/v1/teams", { params: { query: q(c) } }))),
  team: (id: string) => unwrap(client.GET("/api/v1/teams/{team_id}", { params: { path: { team_id: id } } })),
  createTeam: (body: Schemas["TeamCreate"]) => unwrap(client.POST("/api/v1/teams", { body })),
  updateTeam: (id: string, body: Schemas["TeamUpdate"]) => unwrap(client.PATCH("/api/v1/teams/{team_id}", { params: { path: { team_id: id } }, body })),
  deleteTeam: (id: string) => unwrap(client.DELETE("/api/v1/teams/{team_id}", { params: { path: { team_id: id } } })),

  members: (teamId: string) => listAll((c) => unwrap(client.GET("/api/v1/teams/{team_id}/members", { params: { path: { team_id: teamId }, query: q(c) } }))),
  createMember: (teamId: string, body: Schemas["MemberCreate"]) =>
    unwrap(client.POST("/api/v1/teams/{team_id}/members", { params: { path: { team_id: teamId } }, body })),
  putMember: (teamId: string, userId: string, body: Schemas["MemberUpsert"]) =>
    unwrap(client.PUT("/api/v1/teams/{team_id}/members/{user_id}", { params: { path: { team_id: teamId, user_id: userId } }, body })),
  updateMember: (teamId: string, userId: string, body: Schemas["MemberUpdate"]) =>
    unwrap(client.PATCH("/api/v1/teams/{team_id}/members/{user_id}", { params: { path: { team_id: teamId, user_id: userId } }, body })),
  deleteMember: (teamId: string, userId: string) =>
    unwrap(client.DELETE("/api/v1/teams/{team_id}/members/{user_id}", { params: { path: { team_id: teamId, user_id: userId } } })),

  serviceAccounts: (teamId: string) => listAll((c) => unwrap(client.GET("/api/v1/teams/{team_id}/service-accounts", { params: { path: { team_id: teamId }, query: q(c) } }))),
  createServiceAccount: (teamId: string, body: Schemas["ServiceAccountCreate"]) =>
    unwrap(client.POST("/api/v1/teams/{team_id}/service-accounts", { params: { path: { team_id: teamId } }, body })),
  updateServiceAccount: (id: string, body: Schemas["ServiceAccountUpdate"]) =>
    unwrap(client.PATCH("/api/v1/service-accounts/{account_id}", { params: { path: { account_id: id } }, body })),
  deleteServiceAccount: (id: string) =>
    unwrap(client.DELETE("/api/v1/service-accounts/{account_id}", { params: { path: { account_id: id } } })),

  teamKeys: (teamId: string, zone?: string) =>
    listAll((c) => unwrap(client.GET("/api/v1/teams/{team_id}/keys", { params: { path: { team_id: teamId }, query: { ...q(c), ...(zone ? { zone } : {}) } } }))),
  createKey: (teamId: string, body: Schemas["KeyCreate"]) =>
    unwrap(client.POST("/api/v1/teams/{team_id}/keys", { params: { path: { team_id: teamId } }, body })),
  ownKeys: (includeServiceAccounts = false, zone?: string) =>
    listAll((c) =>
      unwrap(
        client.GET("/api/v1/users/me/keys", {
          params: { query: { ...q(c), ...(includeServiceAccounts ? { include_service_accounts: true } : {}), ...(zone ? { zone } : {}) } },
        }),
      ),
    ),
  updateKey: (id: string, body: Schemas["KeyUpdate"]) => unwrap(client.PATCH("/api/v1/keys/{key_id}", { params: { path: { key_id: id } }, body })),
  revokeKey: (id: string) => unwrap(client.POST("/api/v1/keys/{key_id}/revoke", { params: { path: { key_id: id } } })),
  rotateKey: (id: string, body: Schemas["KeyRotate"] = { grace_seconds: 0 }) =>
    unwrap(client.POST("/api/v1/keys/{key_id}/rotate", { params: { path: { key_id: id } }, body })),

  upstreams: () => listAll((c) => unwrap(client.GET("/api/v1/upstreams", { params: { query: q(c) } }))),
  createUpstream: (body: Schemas["UpstreamCreate"]) => unwrap(client.POST("/api/v1/upstreams", { body })),
  updateUpstream: (id: string, body: Schemas["UpstreamUpdate"]) => unwrap(client.PATCH("/api/v1/upstreams/{upstream_id}", { params: { path: { upstream_id: id } }, body })),
  deleteUpstream: (id: string) => unwrap(client.DELETE("/api/v1/upstreams/{upstream_id}", { params: { path: { upstream_id: id } } })),
  upstreamModels: (id: string) => unwrap(client.GET("/api/v1/upstreams/{upstream_id}/models", { params: { path: { upstream_id: id } } })),
  testUpstream: (body: Schemas["UpstreamTestIn"]) => unwrap(client.POST("/api/v1/upstreams/test", { body })),
  testSavedUpstream: (id: string) =>
    unwrap(client.POST("/api/v1/upstreams/{upstream_id}/test", { params: { path: { upstream_id: id } } })),
  testModel: (body: Schemas["ModelTestIn"]) => unwrap(client.POST("/api/v1/models/test", { body })),
  /** Saved-settings Test now of a model's deployment in one zone; the result is kept on the deployment. */
  testDeployment: (id: string, zone: string) =>
    unwrap(client.POST("/api/v1/models/{model_id}/deployments/{zone}/test", { params: { path: { model_id: id, zone } } })),
  putModelDeployment: (id: string, zone: string, body: Schemas["ModelDeploymentIn"]) =>
    unwrap(client.PUT("/api/v1/models/{model_id}/deployments/{zone}", { params: { path: { model_id: id, zone } }, body })),
  deleteModelDeployment: (id: string, zone: string) =>
    unwrap(client.DELETE("/api/v1/models/{model_id}/deployments/{zone}", { params: { path: { model_id: id, zone } } })),

  models: () => listAll((c) => unwrap(client.GET("/api/v1/models", { params: { query: q(c) } }))),
  createModel: (body: Schemas["ModelCreate"]) => unwrap(client.POST("/api/v1/models", { body })),
  updateModel: (id: string, body: Schemas["ModelUpdate"]) => unwrap(client.PATCH("/api/v1/models/{model_id}", { params: { path: { model_id: id } }, body })),
  deleteModel: (id: string) => unwrap(client.DELETE("/api/v1/models/{model_id}", { params: { path: { model_id: id } } })),

  routers: () => listAll((c) => unwrap(client.GET("/api/v1/routers", { params: { query: q(c) } }))),
  createRouter: (body: Schemas["RouterCreate"]) => unwrap(client.POST("/api/v1/routers", { body })),
  updateRouter: (id: string, body: Schemas["RouterUpdate"]) => unwrap(client.PATCH("/api/v1/routers/{router_id}", { params: { path: { router_id: id } }, body })),
  deleteRouter: (id: string) => unwrap(client.DELETE("/api/v1/routers/{router_id}", { params: { path: { router_id: id } } })),

  aliases: () => listAll((c) => unwrap(client.GET("/api/v1/aliases", { params: { query: q(c) } }))),
  modelGroups: () => listAll((c) => unwrap(client.GET("/api/v1/model-groups", { params: { query: q(c) } }))),
  createModelGroup: (body: Schemas["ModelGroupCreate"]) => unwrap(client.POST("/api/v1/model-groups", { body })),
  updateModelGroup: (id: string, body: Schemas["ModelGroupUpdate"]) =>
    unwrap(client.PATCH("/api/v1/model-groups/{group_id}", { params: { path: { group_id: id } }, body })),
  deleteModelGroup: (id: string) => unwrap(client.DELETE("/api/v1/model-groups/{group_id}", { params: { path: { group_id: id } } })),
  createAlias: (body: Schemas["AliasCreate"]) => unwrap(client.POST("/api/v1/aliases", { body })),
  updateAlias: (id: string, body: Schemas["AliasUpdate"]) => unwrap(client.PATCH("/api/v1/aliases/{alias_id}", { params: { path: { alias_id: id } }, body })),
  deleteAlias: (id: string) => unwrap(client.DELETE("/api/v1/aliases/{alias_id}", { params: { path: { alias_id: id } } })),

  guardrails: () => listAll((c) => unwrap(client.GET("/api/v1/guardrails", { params: { query: q(c) } }))),
  guardrail: (id: string) => unwrap(client.GET("/api/v1/guardrails/{guardrail_id}", { params: { path: { guardrail_id: id } } })),
  createGuardrail: (body: Schemas["GuardrailCreate"]) => unwrap(client.POST("/api/v1/guardrails", { body })),
  updateGuardrail: (id: string, body: Schemas["GuardrailUpdate"]) =>
    unwrap(client.PATCH("/api/v1/guardrails/{guardrail_id}", { params: { path: { guardrail_id: id } }, body })),
  deleteGuardrail: (id: string) => unwrap(client.DELETE("/api/v1/guardrails/{guardrail_id}", { params: { path: { guardrail_id: id } } })),
  /** Every binding of one guardrail (installation admins), optionally in one zone. */
  guardrailAttachments: (id: string, zone?: string) =>
    listAll((c) =>
      unwrap(client.GET("/api/v1/guardrails/{guardrail_id}/attachments", { params: { path: { guardrail_id: id }, query: { ...q(c), ...(zone ? { zone } : {}) } } })),
    ),
  attachGuardrail: (id: string, zone: string, scope: GuardrailScope) =>
    unwrap(client.POST("/api/v1/guardrails/{guardrail_id}/attachments", { params: { path: { guardrail_id: id } }, body: { zone, ...scope, force: false } })),
  detachGuardrail: (id: string, attachmentId: string) =>
    unwrap(client.DELETE("/api/v1/guardrails/{guardrail_id}/attachments/{attachment_id}", { params: { path: { guardrail_id: id, attachment_id: attachmentId } } })),
  /** The guardrails bound directly to one scope in one zone, in the order they run. */
  guardrailsForScope: (zone: string, scope: GuardrailScope) =>
    unwrap(client.GET("/api/v1/guardrail-attachments", { params: { query: { zone, ...scope } } })).then((page) => page.items),

  /** Every plugin of one kind, or all three kinds: built-ins plus what connected gateways report. */
  plugins: async (kind?: PluginKind, zone?: string) =>
    (await unwrap(client.GET("/api/v1/plugins", { params: { query: { ...(kind ? { kind } : {}), ...(zone ? { zone } : {}) } } }))).items,

  mcpServers: () => listAll((c) => unwrap(client.GET("/api/v1/mcp-servers", { params: { query: q(c) } }))),
  mcpServer: (id: string) => unwrap(client.GET("/api/v1/mcp-servers/{server_id}", { params: { path: { server_id: id } } })),
  createMcpServer: (body: Schemas["McpServerCreate"]) => unwrap(client.POST("/api/v1/mcp-servers", { body })),
  updateMcpServer: (id: string, body: Schemas["McpServerUpdate"]) =>
    unwrap(client.PATCH("/api/v1/mcp-servers/{server_id}", { params: { path: { server_id: id } }, body })),
  deleteMcpServer: (id: string) => unwrap(client.DELETE("/api/v1/mcp-servers/{server_id}", { params: { path: { server_id: id } } })),
  /** One page of a server's definitions, newest first (a `<`-cursor: only forward). */
  mcpDefinitions: (id: string, query: { state?: McpDefinitionState; kind?: Schemas["McpDefinitionKind"]; limit?: number; cursor?: string } = {}) =>
    unwrap(client.GET("/api/v1/mcp-servers/{server_id}/definitions", { params: { path: { server_id: id }, query: { ...query, limit: query.limit ?? 50 } } })),
  approveMcpDefinition: (serverId: string, definitionId: string) =>
    unwrap(client.POST("/api/v1/mcp-servers/{server_id}/definitions/{definition_id}/approve", { params: { path: { server_id: serverId, definition_id: definitionId } } })),
  rejectMcpDefinition: (serverId: string, definitionId: string) =>
    unwrap(client.POST("/api/v1/mcp-servers/{server_id}/definitions/{definition_id}/reject", { params: { path: { server_id: serverId, definition_id: definitionId } } })),
  discoverMcp: (body: Schemas["McpDiscoverIn"]) => unwrap(client.POST("/api/v1/mcp-servers/discover", { body })),
  catalog: () => listAll((c) => unwrap(client.GET("/api/v1/catalog", { params: { query: q(c) } }))),

  users: () => listAll((c) => unwrap(client.GET("/api/v1/users", { params: { query: q(c) } }))),
  usersPage: (cursor?: string) =>
    unwrap(client.GET("/api/v1/users", { params: { query: { limit: 50, cursor } } })),
  createUser: (body: Schemas["UserCreate"]) => unwrap(client.POST("/api/v1/users", { body })),
  updateUser: (id: string, body: Schemas["UserUpdate"]) => unwrap(client.PATCH("/api/v1/users/{user_id}", { params: { path: { user_id: id } }, body })),
  deleteUser: (id: string) => unwrap(client.DELETE("/api/v1/users/{user_id}", { params: { path: { user_id: id } } })),

  tokens: () => listAll((c) => unwrap(client.GET("/api/v1/users/me/tokens", { params: { query: q(c) } }))),
  createToken: (body: Schemas["TokenCreate"]) => unwrap(client.POST("/api/v1/users/me/tokens", { body })),
  revokeToken: (id: string) => unwrap(client.POST("/api/v1/users/me/tokens/{token_id}/revoke", { params: { path: { token_id: id } } })),

  usage: (query: UsageQuery) =>
    listAll((c) => unwrap(client.GET("/api/v1/usage", { params: { query: { ...query, ...q(c) } } }))),
  /** The ungrouped totals of the range and, with `compare=previous`, of the equal-length range before it. */
  usageTotals: (query: UsageQuery) =>
    unwrap(client.GET("/api/v1/usage", { params: { query: { ...query, group_by: ",", compare: "previous", limit: 1 } } })).then((page) => ({
      current: page.items[0] as UsageRow | undefined,
      previous: page.previous ?? null,
    })),
  /** The top rows of one ranking (called name, key or owner) over the readable teams. */
  usageLeaderboard: (query: LeaderboardQuery) =>
    unwrap(client.GET("/api/v1/usage/leaderboard", { params: { query } })).then((page) => page.items),
  /** One page of the request log, newest first; follow `next_cursor` for older rows. */
  requests: (query: RequestsQuery) =>
    unwrap(client.GET("/api/v1/requests", { params: { query: { limit: 50, ...query } } })),
  /** Firing user-visible alerts on names the caller can call. */
  status: () => unwrap(client.GET("/api/v1/status")).then((body) => body.items),
  incidents: (query: IncidentsQuery) => unwrap(client.GET("/api/v1/incidents", { params: { query: { limit: 50, ...query } } })),
  incident: (id: string) => unwrap(client.GET("/api/v1/incidents/{incident_id}", { params: { path: { incident_id: id } } })),
  audit: (query: { team_id?: string; org_id?: string; actor_id?: string; via?: Schemas["AuditVia"]; action?: string; resource_type?: string; resource_id?: string; from?: string; to?: string } = {}) =>
    listAll((c) => unwrap(client.GET("/api/v1/audit", { params: { query: { ...query, ...q(c) } } }))),

  gateways: (zone?: string) => listAll((c) => unwrap(client.GET("/api/v1/gateways", { params: { query: { ...q(c), zone } } }))),

  configVersions: (zone?: string) => listAll((c) => unwrap(client.GET("/api/v1/config/versions", { params: { query: { ...q(c), zone } } }))),
  /** Installation-wide: the catalog restores for every zone; `zone` names the version list the version came from. */
  rollback: (version: number, force = false, zone?: string) =>
    unwrap(client.POST("/api/v1/config/rollback", { body: { version, ...(force ? { force } : {}), ...(zone ? { zone } : {}) } })),

  putZoneLimits: (zone: string, body: Schemas["ZoneLimitSet"]) =>
    unwrap(client.PUT("/api/v1/zones/{zone}/limits", { params: { path: { zone } }, body })),
  putZoneMemberDefaults: (zone: string, body: Schemas["ZoneMemberDefaultsSet"]) =>
    unwrap(client.PUT("/api/v1/zones/{zone}/member-defaults", { params: { path: { zone } }, body })),
  zones: (includeArchived = false) => unwrap(client.GET("/api/v1/zones", { params: { query: { include_archived: includeArchived } } })).then((page) => page.items),
  updateZone: (zone: string, body: Schemas["ZoneUpdate"]) => unwrap(client.PATCH("/api/v1/zones/{zone}", { params: { path: { zone } }, body })),
  deleteGateway: (zone: string, gatewayId: string) =>
    unwrap(client.DELETE("/api/v1/gateways/{zone}/{gateway_id}", { params: { path: { zone, gateway_id: gatewayId } } })),
  archiveZone: (zone: string) => unwrap(client.DELETE("/api/v1/zones/{zone}", { params: { path: { zone } } })),

  a2aAgents: () => listAll((c) => unwrap(client.GET("/api/v1/a2a-agents", { params: { query: q(c) } }))),
  createA2aAgent: (body: Schemas["A2aAgentCreate"]) => unwrap(client.POST("/api/v1/a2a-agents", { body })),
  updateA2aAgent: (id: string, body: Schemas["A2aAgentUpdate"]) =>
    unwrap(client.PATCH("/api/v1/a2a-agents/{agent_id}", { params: { path: { agent_id: id } }, body })),
  deleteA2aAgent: (id: string) =>
    unwrap(client.DELETE("/api/v1/a2a-agents/{agent_id}", { params: { path: { agent_id: id } } })),
};
