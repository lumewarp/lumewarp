import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate } from "@tanstack/react-router";
import { ActivityIcon } from "lucide-react";
import { useState } from "react";

import { api, type Upstream } from "../api";
import { Badge, CredentialMissingBadge, PageHeader } from "../components/Bits";
import { ConfirmDialog } from "../components/Confirm";
import { CreateButton, IconAction, RowActions } from "../components/RowActions";
import { DataTable } from "../components/Table";
import { useCan, useMut } from "../hooks";
import { useZone } from "../zone";
import { useToast } from "../components/Toast";
import { Tooltip, TooltipContent, TooltipTrigger } from "../components/ui/tooltip";

export const KINDS = [
  { value: "vllm", label: "vLLM" },
  { value: "openai", label: "OpenAI" },
  { value: "openai_compatible", label: "OpenAI-compatible" },
];

type HealthState = Upstream["health"];

const HEALTH: Record<HealthState, { tone: "ok" | "danger" | "muted"; label: string; title: string }> = {
  healthy: { tone: "ok", label: "Healthy", title: "Every connected gateway that checks it reports it healthy." },
  unhealthy: { tone: "danger", label: "Unhealthy", title: "At least one connected gateway reports it unhealthy." },
  unknown: { tone: "muted", label: "Unknown", title: "No connected gateway has reported it yet." },
  not_probed: { tone: "muted", label: "Not probed", title: "No periodic check is configured." },
};

/** An upstream's probe or a model's chat check, as the connected gateways report it. */
type ProbeResult = Upstream["probe"];

const at = (iso: string) => new Date(iso).toLocaleString();

/**
 * Gateway checks first; without one (or before any report), the last Test now of the
 * saved settings shows as Success or Failed.
 */
export function HealthBadge({ health, probe }: { health: HealthState; probe?: ProbeResult }) {
  const lastOk = probe?.ok_at ? `Last succeeded ${at(probe.ok_at)}.` : null;
  let h = HEALTH[health];
  if (probe && (health === "not_probed" || health === "unknown")) {
    h = probe.ok ? { tone: "ok", label: "Success", title: lastOk! } : { tone: "danger", label: "Failed", title: [`Test now failed ${at(probe.at)}.`, lastOk].filter(Boolean).join(" ") };
  } else if (lastOk) {
    h = { ...h, title: `${h.title} ${lastOk}` };
  }
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span tabIndex={0} aria-label={`${h.label}. ${h.title}`} className="inline-flex rounded-md focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none">
          <Badge tone={h.tone}>{h.label}</Badge>
        </span>
      </TooltipTrigger>
      <TooltipContent>{h.title}</TooltipContent>
    </Tooltip>
  );
}

export function Upstreams() {
  const perms = useCan();
  const navigate = useNavigate();
  // Health comes from gateway reports; refresh it while the page is open.
  const { id: zone, zone: zoneRow } = useZone();
  const zoneLabel = zoneRow?.name || zone;
  const all = useQuery({ queryKey: ["upstreams"], queryFn: () => api.upstreams(), refetchInterval: 15000 });
  // Every zone is fetched so an edit page finds any record; the list shows the header zone.
  const list = { ...all, data: all.data?.filter((u) => u.zone === zone) };
  const [deleting, setDeleting] = useState<Upstream | null>(null);
  const remove = useMut((id: string) => api.deleteUpstream(id), "Upstream deleted");
  const edit = (u: Upstream) => void navigate({ to: "/upstreams/$upstreamId", params: { upstreamId: u.id } });

  return (
    <>
      <PageHeader title="Upstreams" hint="Upstreams belong to one zone; the list shows the zone in the header." actions={<CreateButton can={perms.isInstallationAdmin} onClick={() => void navigate({ to: "/upstreams/new" })}>New upstream</CreateButton>} />
      <DataTable
        rows={list.data}
        loading={list.isPending}
        error={list.error}
        onRetry={() => void list.refetch()}
        rowKey={(r) => r.id}
        empty={`No upstreams in ${zoneLabel} yet.`}
        columns={[
          {
            key: "name",
            header: "Name",
            sort: (a, b) => a.name.localeCompare(b.name),
            cell: (r) => (
              <Link to="/upstreams/$upstreamId" params={{ upstreamId: r.id }} className="font-semibold hover:underline">
                {r.name}
              </Link>
            ),
          },
          { key: "kind", header: "Kind", cell: (r) => <Badge tone="info">{KINDS.find((k) => k.value === r.kind)?.label ?? r.kind}</Badge> },
          { key: "url", header: "Base URL", cell: (r) => <code>{r.base_url}</code> },
          { key: "health", header: "Health", cell: (r) => (
              <span className="inline-flex flex-wrap items-center gap-1.5">
                <HealthBadge health={r.health} probe={r.probe} />
                <CredentialMissingBadge gateways={r.credential_missing_gateways} />
              </span>
            ),
          },
          { key: "actions", header: "", cell: (r) => <RowActions extra={perms.isInstallationAdmin && <TestUpstreamAction upstream={r} />} canEdit={perms.isInstallationAdmin} canDelete={perms.isInstallationAdmin} onEdit={() => edit(r)} onDelete={() => setDeleting(r)} /> },
        ]}
      />
      <ConfirmDialog open={!!deleting} title="Delete upstream" message={`Delete “${deleting?.name}”? It must not be used by any model.`} onConfirm={() => remove.mutateAsync(deleting!.id)} onClose={() => setDeleting(null)} />
    </>
  );
}

/** Probes the saved upstream from the control plane and reports in a toast. */
function TestUpstreamAction({ upstream }: { upstream: Upstream }) {
  const toast = useToast();
  const qc = useQueryClient();
  const run = useMutation({
    mutationFn: () => api.testUpstream({ base_url: upstream.base_url, health_url: upstream.health_url, upstream_id: upstream.id, api_key_ref: upstream.api_key_ref }),
    onSettled: () => void qc.invalidateQueries({ queryKey: ["upstreams"] }),
    onSuccess: (r) => {
      const { probe, credential } = r;
      const note = credential === "env_unset" ? " · variable not set on the control plane, sent no key" : "";
      if (probe.ok) toast("success", `${upstream.name}: OK · HTTP ${probe.status} · ${probe.latency_ms} ms${note}`);
      else toast("error", `${upstream.name}: ${probe.status !== null ? `HTTP ${probe.status}` : (probe.error ?? "Failed")} · ${probe.latency_ms} ms${note}`);
    },
    onError: (e: Error) => toast("error", `${upstream.name}: ${e.message}`),
  });
  return <IconAction label="Test" icon={ActivityIcon} busy={run.isPending} onClick={() => run.mutate()} />;
}
