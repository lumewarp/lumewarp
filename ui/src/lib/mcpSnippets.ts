/** Snippets for connecting an MCP client to the control plane's own `/mcp` server (uses a PAT). */
export function controlPlaneMcpSnippets(origin: string) {
  const endpoint = `${origin.replace(/\/+$/, "")}/mcp`;
  const claudeCode = `claude mcp add --transport http lumewarp ${endpoint} --header "Authorization: Bearer <TOKEN>"`;
  const mcpJson = JSON.stringify(
    { mcpServers: { lumewarp: { type: "http", url: endpoint, headers: { Authorization: "Bearer <TOKEN>" } } } },
    null,
    2,
  );
  return { endpoint, claudeCode, mcpJson };
}
