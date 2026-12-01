import { useQuery } from "@tanstack/react-query";
import { useNavigate, useParams } from "@tanstack/react-router";
import { TriangleAlert, UnlinkIcon } from "lucide-react";
import { useState } from "react";
import { api, type Guardrail, type GuardrailAttachment, type Schemas } from "../api";
import { ConfirmDialog } from "../components/Confirm";
import { EditPage, Section } from "../components/EditPage";
import { CheckField, NumberField, SelectField, TextField, useForm } from "../components/Form";
import { PluginRefFields, type PluginRefValue } from "../components/PluginRefFields";
import { IconAction } from "../components/RowActions";
import { DataTable } from "../components/Table";
import { Alert, AlertDescription, AlertTitle } from "../components/ui/alert";
import { useCatalog, useGuardrails, useMut, useOrgs, usePlugins, useTeams } from "../hooks";
import { useZone, ZoneBadge } from "../zone";
import { PageLoading } from "./Access";

const MIB = 1024 * 1024;
const DEFAULT_MAX_BODY = 4 * MIB;
const MAX_MAX_BODY = 32 * MIB;

interface Values {
  name: string;
  mode: Schemas["GuardrailMode"];
  on_error: Schemas["GuardrailOnError"];
  max_body_bytes: number | null;
  plugin: PluginRefValue;
  force: boolean;
}

const blank: Values = {
  name: "",
  mode: "enforce",
  on_error: "fail_closed",
  max_body_bytes: DEFAULT_MAX_BODY,
  plugin: { plugin: "", params: {}, timeout_ms: 0 },
  force: false,
};

const fromGuardrail = (g: Guardrail): Values => ({
  name: g.name,
  mode: g.mode,
  on_error: g.on_error,
  max_body_bytes: g.max_body_bytes,
  plugin: { plugin: g.plugin.plugin, params: g.plugin.params, timeout_ms: g.plugin.timeout_ms },
  force: false,
});

/** A byte count as the largest whole unit, else KiB with one decimal. */
function fmtBytes(n: number): string {
  if (n % MIB === 0) return `${n / MIB} MiB`;
  if (n % 1024 === 0) return `${n / 1024} KiB`;
  if (n >= 1024) return `${(n / 1024).toFixed(1)} KiB`;
  return `${n} bytes`;
}

const ALIAS: Record<string, keyof Values> = { plugin: "plugin", params: "plugin", timeout_ms: "plugin" };

export function GuardrailEdit() {
  const { guardrailId } = useParams({ strict: false }) as { guardrailId?: string };
  const list = useGuardrails();
  const existing = guardrailId ? list.data?.find((g) => g.id === guardrailId) : undefined;
  if (guardrailId && list.isPending) return <PageLoading />;
  if (guardrailId && !existing) {
    return (
      <Alert variant="destructive">
        <AlertDescription>{list.error?.message ?? "Guardrail not found."}</AlertDescription>
      </Alert>
    );
  }
  return <GuardrailForm key={existing?.id ?? "new"} existing={existing} />;
}

function GuardrailForm({ existing }: { existing?: Guardrail }) {
  const navigate = useNavigate();
  const { id: zone } = useZone();
  const [initial] = useState<Values>(() => (existing ? fromGuardrail(existing) : blank));
  // The query PluginRefFields reads, for the gateways a forced save saves past.
  const plugins = usePlugins("llm-middleware", true, undefined, zone);
  const missingFor = (values: Values) => plugins.data?.find((p) => p.name === values.plugin.plugin)?.missing_gateways ?? [];
  const [jsonProblem, setJsonProblem] = useState<string | null>(null);
  const form = useForm<Values>(initial, {
    name: (v) => (!v.trim() ? "Name is required" : undefined),
    plugin: (v) => (!v.plugin ? "Pick a plugin" : jsonProblem ?? undefined),
    max_body_bytes: (v) => (v === null || !Number.isInteger(v) || v < 1 || v > MAX_MAX_BODY ? "Between 1 byte and 32 MiB" : undefined),
    force: (v, all) => (missingFor(all).length > 0 && !v ? "Tick “Save anyway” to save while those gateways lack the plugin" : undefined),
  });
  const v = form.values;
  const missing = missingFor(v);
  const dirty = JSON.stringify(v) !== JSON.stringify(initial);
  const save = useMut(
    (x: Values) => {
      const body = {
        name: x.name.trim(),
        mode: x.mode,
        on_error: x.on_error,
        max_body_bytes: x.max_body_bytes ?? DEFAULT_MAX_BODY,
        plugin: x.plugin.plugin,
        params: (x.plugin.params ?? {}) as Record<string, unknown>,
        timeout_ms: x.plugin.timeout_ms,
        ...(x.force ? { force: true } : {}),
      };
      return existing ? api.updateGuardrail(existing.id, body) : api.createGuardrail(body);
    },
    existing ? "Guardrail saved" : "Guardrail created",
  );
  const changePlugin = (next: PluginRefValue) => {
    if (next.plugin !== v.plugin.plugin) form.set("force", false);
    form.set("plugin", next);
  };

  return (
    <EditPage
      title={existing ? existing.name : "New guardrail"}
      hint="Runs an LLM middleware plugin on the request body before routing; it may allow, rewrite or deny the request."
      back="/guardrails"
      backLabel="Guardrails"
      dirty={dirty}
      submitLabel={existing ? "Save" : "Create"}
      onSubmit={async () => {
        if (!form.validate()) return false;
        if ((await form.run(() => save.mutateAsync(v), ALIAS)) === false) return false;
        await navigate({ to: "/guardrails" });
      }}
    >
      <Section title="Guardrail">
        <TextField label="Name" value={v.name} onChange={(x) => form.set("name", x)} error={form.errors.name} autoFocus={!existing} hint="Unique among guardrails; it is not a callable name." />
        <div className="grid grid-cols-[repeat(auto-fit,minmax(200px,1fr))] gap-3">
          <SelectField<Schemas["GuardrailMode"]>
            label="Mode"
            value={v.mode}
            onChange={(x) => form.set("mode", x)}
            options={[
              { value: "enforce", label: "Enforce" },
              { value: "monitor", label: "Monitor" },
            ]}
            hint="Monitor records what the guardrail would do and never blocks or rewrites a request."
          />
          <SelectField<Schemas["GuardrailOnError"]>
            label="On error"
            value={v.on_error}
            onChange={(x) => form.set("on_error", x)}
            options={[
              { value: "fail_closed", label: "Fail closed" },
              { value: "fail_open", label: "Fail open" },
            ]}
            hint="When the plugin fails or times out, fail closed answers 503 and fail open lets the request through without this guardrail."
          />
        </div>
        <NumberField
          label="Max body (bytes)"
          value={v.max_body_bytes}
          onChange={(x) => form.set("max_body_bytes", x)}
          error={form.errors.max_body_bytes}
          min={1}
          placeholder={String(DEFAULT_MAX_BODY)}
          hint="A larger request body is not inspected and counts as an error, so On error decides it."
          note={v.max_body_bytes ? fmtBytes(v.max_body_bytes) : undefined}
        />
      </Section>

      {missing.length > 0 && (
        <Alert variant="warn" data-testid="missing-gateways">
          <TriangleAlert aria-hidden="true" />
          <AlertTitle>Not available on every gateway</AlertTitle>
          <AlertDescription>
            <p>
              {missing.join(", ")} {missing.length === 1 ? "does" : "do"} not have this plugin. Saving sends them a config they reject, and they stop
              receiving updates, including key revocations, until it is fixed.
            </p>
            <CheckField label="Save anyway" checked={v.force} onChange={(x) => form.set("force", x)} />
            {form.errors.force && (
              <p className="mt-1 text-[13px] text-destructive" role="alert">
                {form.errors.force}
              </p>
            )}
          </AlertDescription>
        </Alert>
      )}

      <Section title="Plugin">
        <PluginRefFields
          kind="llm-middleware"
          zone={zone}
          value={v.plugin}
          onChange={changePlugin}
          errors={form.errors.plugin ? { plugin: form.errors.plugin } : {}}
          onProblem={setJsonProblem}
        />
      </Section>

      {existing && <Attachments guardrail={existing} />}
    </EditPage>
  );
}

/** Every binding of the guardrail in every zone, with remove. */
function Attachments({ guardrail }: { guardrail: Guardrail }) {
  const rows = useQuery({ queryKey: ["guardrail-attachments", guardrail.id], queryFn: () => api.guardrailAttachments(guardrail.id) });
  const { zones } = useZone();
  const orgs = useOrgs();
  const teams = useTeams();
  const catalog = useCatalog();
  const [removing, setRemoving] = useState<GuardrailAttachment | null>(null);
  const remove = useMut((a: GuardrailAttachment) => api.detachGuardrail(guardrail.id, a.id), "Guardrail detached");

  const scopeOf = (a: GuardrailAttachment): { kind: string; name: string } => {
    if (a.org_id) return { kind: "Org", name: orgs.data?.find((o) => o.id === a.org_id)?.name ?? a.org_id.slice(0, 8) };
    if (a.team_id) return { kind: "Team", name: teams.data?.find((t) => t.id === a.team_id)?.name ?? a.team_id.slice(0, 8) };
    if (a.key_id) return { kind: "Key", name: a.key_id.slice(0, 8) };
    const entry = catalog.data?.find((e) => e.id === a.name_id);
    const kind = entry ? entry.kind.charAt(0).toUpperCase() + entry.kind.slice(1) : "Name";
    return { kind, name: entry?.name ?? (a.name_id ?? "").slice(0, 8) };
  };

  return (
    <Section title="Attachments" hint="Where this guardrail runs; bind it from an org, team, key, model, alias or router page.">
      <DataTable
        rows={rows.data ?? []}
        loading={rows.isPending}
        error={rows.error}
        onRetry={() => void rows.refetch()}
        rowKey={(a) => a.id}
        empty="Not attached anywhere."
        columns={[
          {
            key: "zone",
            header: "Zone",
            cell: (a) => {
              const z = zones.find((x) => x.id === a.zone);
              return z ? <ZoneBadge zone={z} /> : a.zone;
            },
          },
          { key: "kind", header: "Scope", cell: (a) => scopeOf(a).kind },
          { key: "name", header: "Name", cell: (a) => <span className="[overflow-wrap:anywhere]">{scopeOf(a).name}</span> },
          {
            key: "actions",
            header: "",
            cell: (a) => (
              <div className="flex justify-end">
                <IconAction label="Remove" icon={UnlinkIcon} className="text-destructive hover:bg-destructive/10 hover:text-destructive" onClick={() => setRemoving(a)} />
              </div>
            ),
          },
        ]}
      />
      <ConfirmDialog
        open={!!removing}
        title="Remove attachment"
        confirmLabel="Remove"
        message={removing ? `Stop running “${guardrail.name}” for ${scopeOf(removing).kind.toLowerCase()} “${scopeOf(removing).name}” in zone ${removing.zone}?` : ""}
        onConfirm={() => remove.mutateAsync(removing!)}
        onClose={() => setRemoving(null)}
      />
    </Section>
  );
}
