import { useQuery } from "@tanstack/react-query";
import { useState } from "react";

import { api } from "../api";
import { Badge, fmtDate, PageHeader } from "../components/Bits";
import { ConfirmDialog } from "../components/Confirm";
import { Dialog } from "../components/Dialog";
import { FormDialog, required, SelectField, TextField, useForm } from "../components/Form";
import { CreateButton } from "../components/RowActions";
import { useShowSecret } from "../components/SecretProvider";
import { DataTable } from "../components/Table";
import { Button } from "../components/ui/button";
import { CodeBlock } from "../components/ui/code-block";
import { useMe, useMut } from "../hooks";
import { runTokenSecretMutation } from "../lib/keySecret";
import { controlPlaneMcpSnippets } from "../lib/mcpSnippets";

/** When a personal access token minted here stops authenticating; the API has no maximum. */
const TOKEN_EXPIRY = [
  { value: "none", label: "No expiry" },
  { value: "30", label: "30 days" },
  { value: "90", label: "90 days" },
];

const tokenExpiry = (choice: string) =>
  choice === "none" ? null : new Date(Date.now() + Number(choice) * 86_400_000).toISOString();

/** Personal access tokens: the caller's credentials for the control-plane API and its MCP server. */
export function Tokens() {
  const me = useMe();
  const list = useQuery({ queryKey: ["tokens"], queryFn: () => api.tokens(), enabled: me.data?.kind !== "break_glass" && !!me.data?.user_id });
  const showSecret = useShowSecret();
  const [creating, setCreating] = useState(false);
  const [connecting, setConnecting] = useState(false);
  const [revoking, setRevoking] = useState<string | null>(null);
  const form = useForm({ name: "", expiry: "90" }, { name: required("Name") });
  const create = useMut((body: { name: string; expires_at: string | null }) =>
    runTokenSecretMutation(() => api.createToken(body), (value) => showSecret({ value, title: "Token created" })),
  );
  const revoke = useMut((id: string) => api.revokeToken(id), "Token revoked");

  if (me.data && !me.data.user_id)
    return (
      <>
        <PageHeader title="Personal access tokens" />
        <p className="text-muted-foreground">The break-glass session is not tied to a user, so it has no personal access tokens.</p>
      </>
    );
  return (
    <>
      <PageHeader
        title="Personal access tokens"
        hint="A token carries your full permissions for the control-plane API and its MCP server; it is shown only once."
        actions={
          <div className="flex flex-wrap items-center gap-2">
            <Button variant="outline" onClick={() => setConnecting(true)}>
              Connect an MCP client
            </Button>
            <CreateButton
              onClick={() => {
                form.reset();
                setCreating(true);
              }}
            >
              New token
            </CreateButton>
          </div>
        }
      />
      <DataTable
        rows={list.data}
        loading={list.isPending}
        error={list.error}
        onRetry={() => void list.refetch()}
        rowKey={(r) => r.id}
        empty="No tokens."
        columns={[
          { key: "name", header: "Name", cell: (r) => (<><strong>{r.name}</strong> <code className="text-muted-foreground">{r.display_prefix}…</code></>) },
          { key: "created", header: "Created", cell: (r) => fmtDate(r.created_at) },
          { key: "expires", header: "Expires", cell: (r) => fmtDate(r.expires_at) },
          { key: "used", header: "Last used", cell: (r) => fmtDate(r.last_used_at) },
          { key: "actions", header: "", cell: (r) => (r.revoked_at ? <Badge>Revoked</Badge> : <div className="flex justify-end gap-1.5 whitespace-nowrap"><Button variant="ghost" size="sm" className="text-destructive hover:bg-destructive/10 hover:text-destructive" onClick={() => setRevoking(r.id)}>Revoke</Button></div>) },
        ]}
      />
      <FormDialog
        open={creating}
        title="New personal access token"
        submitLabel="Create token"
        onClose={() => setCreating(false)}
        onSubmit={() =>
          form.validate()
            ? form.run(() => create.mutateAsync({ name: form.values.name, expires_at: tokenExpiry(form.values.expiry) }))
            : false
        }
      >
        <TextField label="Name" value={form.values.name} onChange={(v) => form.set("name", v)} error={form.errors.name} autoFocus placeholder="laptop" />
        <SelectField label="Expiry" value={form.values.expiry} onChange={(value) => form.set("expiry", value)} options={TOKEN_EXPIRY} />
      </FormDialog>
      <McpConnectDialog open={connecting} onClose={() => setConnecting(false)} />
      <ConfirmDialog open={!!revoking} title="Revoke token" confirmLabel="Revoke" message="Anything using this token stops working immediately." onConfirm={() => revoke.mutateAsync(revoking!)} onClose={() => setRevoking(null)} />
    </>
  );
}

/** The control plane serves the MCP server next to the UI, so the snippet follows the page's origin. */
function McpConnectDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const { endpoint, claudeCode, mcpJson } = controlPlaneMcpSnippets(window.location.origin);
  return (
    <Dialog open={open} onClose={onClose} title="Connect an MCP client">
      <div className="flex flex-col gap-4 text-sm">
        <p className="m-0 text-muted-foreground">
          Use a personal access token from this page: it carries your full permissions, so give it an expiry.
        </p>
        <section className="flex min-w-0 flex-col gap-1.5">
          <h3 className="m-0 font-semibold">Endpoint</h3>
          <CodeBlock code={endpoint} label="endpoint URL" />
        </section>
        <section className="flex min-w-0 flex-col gap-1.5">
          <h3 className="m-0 font-semibold">Claude Code</h3>
          <CodeBlock code={claudeCode} label="Claude Code command" />
        </section>
        <section className="flex min-w-0 flex-col gap-1.5">
          <h3 className="m-0 font-semibold">Cursor / VS Code</h3>
          <CodeBlock code={mcpJson} label="Cursor and VS Code mcp.json" />
        </section>
        <section className="flex min-w-0 flex-col gap-1.5">
          <h3 className="m-0 font-semibold">claude.ai connector</h3>
          <p className="m-0 text-muted-foreground">
            Add a custom connector with the endpoint URL above and set its Request headers to{" "}
            <code className="font-mono text-xs">Authorization: Bearer &lt;TOKEN&gt;</code>.
          </p>
        </section>
      </div>
    </Dialog>
  );
}
