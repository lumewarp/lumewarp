import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate } from "@tanstack/react-router";
import { ActivityIcon } from "lucide-react";
import { useMemo, useState } from "react";

import { api, type Model } from "../api";
import { fmtTokens, fmtUsd, NameLabel, PageHeader, TypeBadge } from "../components/Bits";
import { ConfirmDialog } from "../components/Confirm";
import { CreateButton, IconAction, RowActions } from "../components/RowActions";
import { SearchBox } from "../components/Search";
import { useToast } from "../components/Toast";
import { DataTable } from "../components/Table";
import { useCan, useMut, useUpstreams } from "../hooks";
import { matches } from "../lib/catalog";
import { MODEL_TYPES, type ModelType, typeLabel } from "../lib/modelType";
import { SelectControl } from "../components/Form";
import { HealthBadge } from "./Upstreams";
import { useZone, ZoneBadge } from "../zone";

export function Models() {
  const perms = useCan();
  const navigate = useNavigate();
  // Health comes from gateway reports; refresh it while the page is open.
  const list = useQuery({ queryKey: ["models"], queryFn: () => api.models(), refetchInterval: 15000 });
  const upstreams = useUpstreams();
  const [search, setSearch] = useState("");
  const [type, setType] = useState<ModelType | "">("");
  const [deleting, setDeleting] = useState<Model | null>(null);
  const remove = useMut((id: string) => api.deleteModel(id), "Model deleted");
  const { id: zone, zone: zoneRow, zones } = useZone();
  const zoneLabel = zoneRow?.name || zone;
  const here = (m: Model) => (m.deployments ?? []).find((d) => d.zone === zone);
  const mapped = (m: Model) => {
    const d = here(m);
    return d ? `${d.upstream_name}/${d.upstream_model}` : "";
  };

  const rows = useMemo(
    () => (list.data ?? []).filter((m) => (!type || m.model_type === type) && matches(search, m.name, ...(m.deployments ?? []).map((d) => d.upstream_model), m.model_type, typeLabel(m.model_type))),
    [list.data, search, type],
  );

  return (
    <>
      <PageHeader title="Models" actions={<CreateButton can={perms.isInstallationAdmin} onClick={() => void navigate({ to: "/models/new" })}>New model</CreateButton>} />
      <div className="mb-4 flex flex-wrap items-start gap-3 [&>div]:mb-0">
        <div className="min-w-60 flex-1 [&>div]:max-w-md">
          <SearchBox value={search} onChange={setSearch} label="Search models" placeholder="Name, type or upstream model" />
        </div>
        <div className="w-48">
          <SelectControl id="models-type-filter" aria-label="Filter by type" value={type} onChange={(x) => setType(x as ModelType | "")} options={[{ value: "", label: "All types" }, ...MODEL_TYPES]} />
        </div>
      </div>
      <DataTable
        rows={rows}
        loading={list.isPending || upstreams.isPending}
        error={list.error ?? upstreams.error}
        onRetry={() => {
          void list.refetch();
          void upstreams.refetch();
        }}
        rowKey={(r) => r.id}
        empty={search || type ? "No models match your search." : "No models yet."}
        columns={[
          {
            key: "name",
            header: "Name",
            sort: (a, b) => a.name.localeCompare(b.name),
            cell: (r) => (
              <Link to="/models/$modelId" params={{ modelId: r.id }} className="font-semibold hover:underline">
                <NameLabel kind="model" name={r.name} />
              </Link>
            ),
          },
          { key: "type", header: "Type", sort: (a, b) => a.model_type.localeCompare(b.model_type), cell: (r) => <TypeBadge type={r.model_type} /> },
          {
            key: "maps",
            header: `Mapped name in ${zoneLabel}`,
            sort: (a, b) => mapped(a).localeCompare(mapped(b)),
            cell: (r) =>
              here(r) ? (
                <code className="text-muted-foreground">{mapped(r)}</code>
              ) : (
                <span className="text-muted-foreground" data-testid={`not-deployed-${r.name}`}>
                  not deployed in {zoneLabel}
                </span>
              ),
          },
          { key: "health", header: `Health in ${zoneLabel}`, cell: (r) => (here(r) ? <HealthBadge health={here(r)!.health} probe={here(r)!.probe} /> : <span className="text-muted-foreground">—</span>) },
          {
            key: "zones",
            header: "Deployed in",
            hideBelow: "md",
            cell: (r) => (
              <span className="inline-flex flex-wrap gap-x-3 gap-y-1" data-testid={`deployments-${r.name}`}>
                {(r.deployments ?? []).length === 0 && <span className="text-muted-foreground">nowhere</span>}
                {(r.deployments ?? []).map((d) => (
                  <span key={d.zone} className={d.zone === zone ? "font-semibold" : "text-muted-foreground"} data-current={d.zone === zone ? "true" : undefined}>
                    <ZoneBadge zone={zones.find((z) => z.id === d.zone) ?? { id: d.zone, name: "", color: "gray" }} />
                  </span>
                ))}
              </span>
            ),
          },
          { key: "length", header: "Input / Output length", align: "right", hideBelow: "lg", cell: (r) => <Length model={r} /> },
          { key: "price", header: "Input / Output price", align: "right", hideBelow: "lg", cell: (r) => <Price model={r} /> },
          { key: "actions", header: "", cell: (r) => <RowActions extra={perms.isInstallationAdmin && <TestModelAction model={r} zone={zone} />} canEdit={perms.isInstallationAdmin} canDelete={perms.isInstallationAdmin} onEdit={() => void navigate({ to: "/models/$modelId", params: { modelId: r.id } })} onDelete={() => setDeleting(r)} /> },
        ]}
      />
      <ConfirmDialog open={!!deleting} title="Delete model" message={`Delete “${deleting?.name}”? It must not be used by any router, fallback or alias.`} onConfirm={() => remove.mutateAsync(deleting!.id)} onClose={() => setDeleting(null)} />
    </>
  );
}

/** Sends a short probe request to the saved model from the control plane and reports in a toast. */
function TestModelAction({ model, zone }: { model: Model; zone: string }) {
  const toast = useToast();
  const qc = useQueryClient();
  const first = (model.deployments ?? []).find((d) => d.zone === zone);
  const run = useMutation({
    mutationFn: () => api.testModel({ model_type: model.model_type, upstream_id: first!.upstream_id, upstream_model: first!.upstream_model, default_body: model.default_body ?? null, model_id: model.id, zone }),
    onSettled: () => void qc.invalidateQueries({ queryKey: ["models"] }),
    onSuccess: (r) => {
      const { probe, reply } = r;
      if (probe.ok) toast("success", `${model.name}: OK · HTTP ${probe.status} · ${probe.latency_ms} ms${reply ? ` · ${reply}` : ""}`);
      else toast("error", `${model.name}: ${probe.status !== null ? `HTTP ${probe.status}` : (probe.error ?? "Failed")} · ${probe.latency_ms} ms`);
    },
    onError: (e: Error) => toast("error", `${model.name}: ${e.message}`),
  });
  if (!first) return null;
  return <IconAction label="Test" icon={ActivityIcon} busy={run.isPending} onClick={() => run.mutate()} />;
}

/** "input / output" with "--" for an unset side; the units are in the tooltip. Both price and length columns use it. */
function InOut({ input, output, title, extra }: { input: string | null; output: string | null; title: string; extra?: string }) {
  const side = (x: string | null) => (x === null ? <span className="text-muted-foreground">--</span> : x);
  return (
    <span title={title} className="whitespace-nowrap tabular-nums">
      {side(input)}
      <span className="text-muted-foreground"> / </span>
      {side(output)}
      {extra && <span className="text-muted-foreground"> · {extra}</span>}
    </span>
  );
}

function Length({ model: m }: { model: Model }) {
  const tokens = (n: number | null) => (n === null ? "not set" : `${n.toLocaleString()} tokens`);
  return <InOut input={m.max_input_tokens === null ? null : fmtTokens(m.max_input_tokens)} output={m.max_output_tokens === null ? null : fmtTokens(m.max_output_tokens)} title={`Input ${tokens(m.max_input_tokens)}, output ${tokens(m.max_output_tokens)}`} />;
}

/** Per 1M tokens; embedding has no output price, transcription may add a price per audio second and passthrough one per request. */
function Price({ model: m }: { model: Model }) {
  const price = (n: number | null) => (n === null ? null : fmtUsd(n));
  const audio = m.price_nano_usd_per_audio_second === null ? undefined : `${fmtUsd(m.price_nano_usd_per_audio_second)} / s`;
  const request = m.price_nano_usd_per_request === null ? undefined : `${fmtUsd(m.price_nano_usd_per_request)} / request`;
  const extra = [audio, request].filter(Boolean).join(" · ") || undefined;
  return <InOut input={price(m.price_input_nano_usd_per_mtok)} output={price(m.price_output_nano_usd_per_mtok)} extra={extra} title={`Per 1M tokens${audio ? ", audio per second" : ""}${request ? ", plus per request" : ""}`} />;
}
