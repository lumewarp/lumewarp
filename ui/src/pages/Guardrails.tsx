import { Link, useNavigate } from "@tanstack/react-router";
import { useMemo, useState } from "react";
import { api, type Guardrail } from "../api";
import { PageHeader } from "../components/Bits";
import { ConfirmDialog } from "../components/Confirm";
import { GuardrailModeBadge } from "../components/Guardrails";
import { CreateButton, RowActions } from "../components/RowActions";
import { SearchBox } from "../components/Search";
import { DataTable } from "../components/Table";
import { useCan, useGuardrails, useMut } from "../hooks";
import { matches } from "../lib/catalog";

const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? "" : "s"}`;

export const ON_ERROR_LABEL = { fail_closed: "Fail closed", fail_open: "Fail open" } as const;

export function Guardrails() {
  const perms = useCan();
  const list = useGuardrails();
  const [search, setSearch] = useState("");
  const [deleting, setDeleting] = useState<Guardrail | null>(null);
  const navigate = useNavigate();
  const remove = useMut((id: string) => api.deleteGuardrail(id), "Guardrail deleted");
  const rows = useMemo(() => (list.data ?? []).filter((g) => matches(search, g.name, g.plugin.plugin)), [list.data, search]);
  const edit = (g: Guardrail) => void navigate({ to: "/guardrails/$guardrailId", params: { guardrailId: g.id } });

  return (
    <>
      <PageHeader
        title="Guardrails"
        hint="A guardrail runs an LLM middleware plugin on a request body before routing; bind it to an org, team, key or name in a zone."
        actions={
          <CreateButton can={perms.isInstallationAdmin} onClick={() => void navigate({ to: "/guardrails/new" })}>
            New guardrail
          </CreateButton>
        }
      />
      <SearchBox value={search} onChange={setSearch} label="Search guardrails" placeholder="Name or plugin" />
      <DataTable
        rows={rows}
        loading={list.isPending}
        error={list.error}
        onRetry={() => void list.refetch()}
        rowKey={(g) => g.id}
        empty={search ? "No guardrails match your search." : "No guardrails yet."}
        columns={[
          {
            key: "name",
            header: "Name",
            sort: (a, b) => a.name.localeCompare(b.name),
            cell: (g) => (
              <Link to="/guardrails/$guardrailId" params={{ guardrailId: g.id }} className="font-semibold hover:underline">
                {g.name}
              </Link>
            ),
          },
          { key: "mode", header: "Mode", sort: (a, b) => a.mode.localeCompare(b.mode), cell: (g) => <GuardrailModeBadge mode={g.mode} /> },
          { key: "plugin", header: "Plugin", sort: (a, b) => a.plugin.plugin.localeCompare(b.plugin.plugin), cell: (g) => <span className="font-mono text-[13px]">{g.plugin.plugin}</span> },
          { key: "on_error", header: "On error", cell: (g) => ON_ERROR_LABEL[g.on_error] },
          { key: "attachments", header: "Attachments", sort: (a, b) => a.attachments - b.attachments, cell: (g) => g.attachments },
          {
            key: "actions",
            header: "",
            cell: (g) => <RowActions canEdit={perms.isInstallationAdmin} canDelete={perms.isInstallationAdmin} onEdit={() => edit(g)} onDelete={() => setDeleting(g)} />,
          },
        ]}
      />
      <ConfirmDialog
        open={!!deleting}
        title="Delete guardrail"
        message={`Delete guardrail “${deleting?.name}”? ${deleting?.attachments ? `Its ${plural(deleting.attachments, "attachment")} will be removed and those requests stop running it.` : "It is not attached anywhere."}`}
        onConfirm={() => remove.mutateAsync(deleting!.id)}
        onClose={() => setDeleting(null)}
      />
    </>
  );
}
