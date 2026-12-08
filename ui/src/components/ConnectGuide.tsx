import { Link } from "@tanstack/react-router";
import { ChevronDownIcon, ChevronRightIcon, ExternalLink } from "lucide-react";
import { useState } from "react";

import { Badge } from "@/components/Bits";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { CodeBlock } from "@/components/ui/code-block";
import { HelpTip } from "@/components/ui/help-tip";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { docsUrl } from "@/lib/docs";
import { controlPlaneMcpSnippets } from "@/lib/mcpSnippets";
import { useZone } from "@/zone";

const GATEWAY_PLACEHOLDER = "https://<your-gateway>";

type Tab = "openai" | "anthropic" | "mcp" | "a2a" | "lumewarp-mcp";

/** The manual pages each tab points at; Errors and Playground follow on every tab. */
const MANUAL: Record<Tab, { path: string; label: string }[]> = {
  openai: [
    { path: "using/", label: "Authentication and keys" },
    { path: "using/endpoints", label: "Endpoints" },
  ],
  anthropic: [
    { path: "using/claude-code", label: "Claude Code" },
    { path: "using/anthropic-messages", label: "Anthropic Messages API" },
  ],
  mcp: [{ path: "using/mcp", label: "MCP gateway" }],
  a2a: [{ path: "using/a2a", label: "A2A gateway" }],
  "lumewarp-mcp": [{ path: "self-service/mcp-client", label: "Control-plane MCP client" }],
};
const ALWAYS = [
  { path: "using/errors", label: "Error codes" },
  { path: "self-service/playground", label: "Playground" },
];

function ManualLink({ path, children }: { path: string; children: string }) {
  return (
    <a
      href={docsUrl(path)}
      target="_blank"
      rel="noopener noreferrer"
      className="inline-flex items-center gap-1 text-primary underline-offset-4 hover:underline"
    >
      <span>{children}</span>
      <ExternalLink className="size-3 shrink-0" aria-hidden="true" />
    </a>
  );
}

/** One snippet with its heading. */
function Snippet({ title, code, label }: { title?: string; code: string; label: string }) {
  return (
    <div className="flex min-w-0 flex-col gap-1.5">
      {title && <h3 className="m-0 text-sm font-semibold">{title}</h3>}
      <CodeBlock code={code} label={label} />
    </div>
  );
}

/**
 * Quick-start snippets for every Lumewarp entry point, built from the selected zone's public gateway
 * URL (a placeholder when unset), one snippet at a time, with links into the manual.
 */
export function ConnectGuide({ open, onOpenChange }: { open: boolean; onOpenChange: (open: boolean) => void }) {
  const zone = useZone();
  const [tab, setTab] = useState<Tab>("openai");
  const configured = zone.zone?.gateway_public_url?.trim();
  const gw = configured ? configured.replace(/\/+$/, "") : GATEWAY_PLACEHOLDER;

  const openaiCurl = `curl -s ${gw}/v1/chat/completions \\
  -H "Authorization: Bearer <YOUR_KEY>" \\
  -H "Content-Type: application/json" \\
  -d '{
    "model": "<MODEL>",
    "messages": [{"role": "user", "content": "Hello"}]
  }'`;

  const openaiPython = `from openai import OpenAI

client = OpenAI(base_url="${gw}/v1", api_key="<YOUR_KEY>")
response = client.chat.completions.create(
    model="<MODEL>",
    messages=[{"role": "user", "content": "Hello"}],
)
print(response.choices[0].message.content)`;

  const claudeCode = `export ANTHROPIC_BASE_URL=${gw}
export ANTHROPIC_AUTH_TOKEN=<YOUR_KEY>
export ANTHROPIC_MODEL=<MODEL>
claude`;

  const anthropicCurl = `curl -s ${gw}/v1/messages \\
  -H "Authorization: Bearer <YOUR_KEY>" \\
  -H "anthropic-version: 2023-06-01" \\
  -H "Content-Type: application/json" \\
  -d '{
    "model": "<MODEL>",
    "max_tokens": 256,
    "messages": [{"role": "user", "content": "Hello"}]
  }'`;

  const mcpGateway = `claude mcp add --transport http lumewarp-gateway ${gw}/mcp --header "X-Lumewarp-Key: <YOUR_KEY>"`;

  const a2aSend = `curl -s ${gw}/a2a/<AGENT> \\
  -H "X-Lumewarp-Key: <YOUR_KEY>" \\
  -H "A2A-Version: 1.0" \\
  -H "Content-Type: application/json" \\
  -d '{
    "jsonrpc": "2.0",
    "id": 1,
    "method": "SendMessage",
    "params": {"message": {"messageId": "msg-1", "role": "ROLE_USER", "parts": [{"text": "Hello", "mediaType": "text/plain"}]}}
  }'`;

  const cpMcp = controlPlaneMcpSnippets(window.location.origin);
  const Chevron = open ? ChevronDownIcon : ChevronRightIcon;

  return (
    <section className="mb-6" aria-labelledby="connect-guide-title" data-testid="connect-guide">
      <div className="mb-3 flex flex-wrap items-center justify-between gap-x-3 gap-y-1">
        <h2 id="connect-guide-title" className="m-0 flex items-center gap-1">
          <Button
            variant="ghost"
            size="sm"
            className="-ml-2 h-auto px-2 py-0.5 text-[length:inherit] font-[inherit]"
            aria-expanded={open}
            aria-controls="connect-guide-body"
            onClick={() => onOpenChange(!open)}
          >
            <Chevron className="size-4" aria-hidden="true" />
            Connect
          </Button>
          <HelpTip
            label="Connect"
            text="Replace <YOUR_KEY> with an API key, <MODEL> with a model listed under Teams, <AGENT> with an A2A agent name and <TOKEN> with a personal access token."
          />
        </h2>
        <p className="m-0 text-xs text-muted-foreground" data-testid="connect-gateway-note">
          {configured ? (
            <>
              Gateway <code className="font-mono text-foreground">{gw}</code>
            </>
          ) : (
            "No public gateway URL is set for this zone, so the snippets use a placeholder."
          )}
        </p>
      </div>
      {open && (
        <Card id="connect-guide-body" className="gap-3 p-4 shadow-none sm:p-5">
          <Tabs value={tab} onValueChange={(value) => setTab(value as Tab)} className="gap-3">
            <TabsList className="h-auto w-full flex-wrap justify-start">
              <TabsTrigger value="openai">OpenAI API</TabsTrigger>
              <TabsTrigger value="anthropic">Anthropic &amp; Claude Code</TabsTrigger>
              <TabsTrigger value="mcp" className="gap-1.5">
                <span>MCP</span>
                <Badge tone="info">Beta</Badge>
              </TabsTrigger>
              <TabsTrigger value="a2a" className="gap-1.5">
                <span>A2A</span>
                <Badge tone="info">Beta</Badge>
              </TabsTrigger>
              <TabsTrigger value="lumewarp-mcp">Lumewarp MCP</TabsTrigger>
            </TabsList>

            <TabsContent value="openai">
              {/* curl or Python: one snippet on screen at a time. */}
              <Tabs defaultValue="curl" className="gap-2">
                <TabsList className="h-8">
                  <TabsTrigger value="curl" className="text-xs">
                    curl
                  </TabsTrigger>
                  <TabsTrigger value="python" className="text-xs">
                    Python
                  </TabsTrigger>
                </TabsList>
                <TabsContent value="curl">
                  <Snippet code={openaiCurl} label="OpenAI curl example" />
                </TabsContent>
                <TabsContent value="python">
                  <Snippet code={openaiPython} label="OpenAI Python example" />
                </TabsContent>
              </Tabs>
            </TabsContent>

            <TabsContent value="anthropic">
              <Tabs defaultValue="claude-code" className="gap-2">
                <TabsList className="h-8">
                  <TabsTrigger value="claude-code" className="text-xs">
                    Claude Code
                  </TabsTrigger>
                  <TabsTrigger value="messages" className="text-xs">
                    Messages API
                  </TabsTrigger>
                </TabsList>
                <TabsContent value="claude-code">
                  <Snippet code={claudeCode} label="Claude Code environment variables" />
                </TabsContent>
                <TabsContent value="messages">
                  <Snippet code={anthropicCurl} label="Anthropic Messages curl example" />
                </TabsContent>
              </Tabs>
            </TabsContent>

            <TabsContent value="mcp" className="flex min-w-0 flex-col gap-2">
              <Snippet code={mcpGateway} label="Gateway MCP command" />
              <p className="m-0 text-xs text-muted-foreground">
                The gateway's MCP endpoints take <code className="font-mono">X-Lumewarp-Key</code>, not{" "}
                <code className="font-mono">Authorization: Bearer</code>.
              </p>
            </TabsContent>

            <TabsContent value="a2a" className="flex min-w-0 flex-col gap-2">
              <Snippet code={a2aSend} label="A2A send message curl example" />
              <p className="m-0 text-xs text-muted-foreground">
                Every call takes <code className="font-mono">X-Lumewarp-Key</code>; JSON-RPC calls also send{" "}
                <code className="font-mono">A2A-Version: 1.0</code>. <code className="font-mono">GET {"/a2a"}</code> lists the agents you may call.
              </p>
            </TabsContent>

            <TabsContent value="lumewarp-mcp" className="flex min-w-0 flex-col gap-2">
              <Snippet code={cpMcp.claudeCode} label="Lumewarp MCP Claude Code command" />
              <p className="m-0 text-xs text-muted-foreground">
                Manages your Lumewarp account and keys with a personal access token (<code className="font-mono">lwp-…</code>), not an{" "}
                <code className="font-mono">lw-</code> key: create one and find the Cursor and VS Code setup under{" "}
                <Link to="/tokens" className="text-primary underline-offset-4 hover:underline">
                  Personal access tokens
                </Link>
                .
              </p>
            </TabsContent>
          </Tabs>

          <p className="m-0 flex flex-wrap items-center gap-x-3 gap-y-1 border-t pt-3 text-xs text-muted-foreground">
            <span>Manual:</span>
            {[...MANUAL[tab], ...ALWAYS].map((link) => (
              <ManualLink key={link.path} path={link.path}>
                {link.label}
              </ManualLink>
            ))}
          </p>
        </Card>
      )}
    </section>
  );
}
