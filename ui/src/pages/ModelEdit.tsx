import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate, useParams } from "@tanstack/react-router";
import { PlusIcon, Trash2Icon } from "lucide-react";
import { useEffect, useState } from "react";

import { api, ApiError, type Model, type ModelTest } from "../api";
import { Badge, nanoToUsd, usdToNano } from "../components/Bits";
import { GuardrailSection } from "../components/Guardrails";
import { EditPage, Section } from "../components/EditPage";
import { DataTable } from "../components/Table";
import { CheckField, Field, NumberField, required, SelectField, SwitchField, TextField, useForm } from "../components/Form";
import { Alert, AlertDescription } from "../components/ui/alert";
import { Button } from "../components/ui/button";
import { ComboboxField } from "../components/ui/combobox-field";
import { DescriptionDetails, DescriptionList, DescriptionTerm } from "../components/ui/description-list";
import { HelpTip } from "../components/ui/help-tip";
import { Input } from "../components/ui/input";
import { Textarea } from "../components/ui/textarea";
import { useAliases, useModels, useMut, useNames, useRouters, useUpstreams } from "../hooks";
import { useZone, ZoneBadge } from "../zone";
import { usedBy } from "../lib/catalog";
import { MODEL_TYPES, type ModelType, typeLabel } from "../lib/modelType";
import { PageLoading } from "./Access";
import { gatewayCredentialText, probeErrorText, savedTestError, testPath, type TestPath } from "../lib/probe";
import { ProbeRow } from "./UpstreamEdit";
import { HealthBadge } from "./Upstreams";

type Mode = Model["reasoning"]["mode"];
/** Keys the gateway owns; the API refuses them in a default body or a reasoning fragment. */
const RESERVED = ["model", "stream", "stream_options"];
/** Level names the API accepts. */
const LEVEL_NAME = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,31}$/;

const MODES: { value: Mode; label: string }[] = [
  { value: "mapped", label: "Map levels to request fields" },
  { value: "strip", label: "Remove reasoning_effort" },
  { value: "passthrough", label: "Pass through with a default level" },
];

/** One mapped level; `key` only identifies the row in the list. */
interface LevelRow {
  key: number;
  name: string;
  json: string;
}
let rowSeq = 1000;
const newRow = (name = "", json = ""): LevelRow => ({ key: rowSeq++, name, json });

const thinking = (key: string, on: boolean) => `{"chat_template_kwargs": {"${key}": ${on}}}`;
const rowsOf = (entries: [string, string][]): LevelRow[] => entries.map(([name, json], i) => ({ key: i, name, json }));
const PRESETS: { label: string; mode: Mode; rows?: [string, string][]; level?: string }[] = [
  { label: "Qwen3 (enable_thinking)", mode: "mapped", rows: [["none", thinking("enable_thinking", false)], ["low", thinking("enable_thinking", true)], ["medium", thinking("enable_thinking", true)], ["high", thinking("enable_thinking", true)]] },
  { label: "DeepSeek (thinking)", mode: "mapped", rows: [["none", thinking("thinking", false)], ["low", thinking("thinking", true)], ["medium", thinking("thinking", true)], ["high", thinking("thinking", true)]] },
  { label: "OpenAI standard levels", mode: "passthrough", level: "medium" },
  { label: "Remove (no reasoning control)", mode: "strip" },
];

interface Values {
  model_type: ModelType | "";
  name: string;
  keep_old_name_as_alias: boolean;
  /** Whether the model is deployed in the header zone; off removes this zone's deployment. */
  deploy: boolean;
  upstream_id: string;
  upstream_model: string;
  max_input_tokens: number | null;
  max_output_tokens: number | null;
  price_in: number | null;
  price_out: number | null;
  price_audio: number | null;
  price_request: number | null;
  default_body: string;
  reasoning_on: boolean;
  reasoning_mode: Mode;
  levels: LevelRow[];
  reasoning_default: string;
  check_enabled: boolean;
  check_interval_ms: number | null;
  check_timeout_ms: number | null;
  check_unhealthy: number | null;
  check_healthy: number | null;
}

const blank: Values = {
  model_type: "",
  name: "",
  keep_old_name_as_alias: true,
  deploy: true,
  upstream_id: "",
  upstream_model: "",
  max_input_tokens: null,
  max_output_tokens: null,
  price_in: null,
  price_out: null,
  price_audio: null,
  price_request: null,
  default_body: "",
  reasoning_on: false,
  reasoning_mode: "mapped",
  levels: [],
  reasoning_default: "",
  check_enabled: false,
  check_interval_ms: 60000,
  check_timeout_ms: 10000,
  check_unhealthy: null,
  check_healthy: null,
};

const fromModel = (m: Model, zone: string): Values => {
  const deployment = (m.deployments ?? []).find((d) => d.zone === zone);
  return {
  model_type: m.model_type,
  name: m.name,
  keep_old_name_as_alias: true,
  deploy: !!deployment,
  upstream_id: deployment?.upstream_id ?? "",
  upstream_model: deployment?.upstream_model ?? "",
  max_input_tokens: m.max_input_tokens,
  max_output_tokens: m.max_output_tokens,
  price_in: nanoToUsd(m.price_input_nano_usd_per_mtok),
  price_out: nanoToUsd(m.price_output_nano_usd_per_mtok),
  price_audio: nanoToUsd(m.price_nano_usd_per_audio_second),
  price_request: nanoToUsd(m.price_nano_usd_per_request),
  default_body: m.default_body ? JSON.stringify(m.default_body, null, 2) : "",
  // Pass through without a default level changes nothing, which is the same as no handling.
  reasoning_on: !(m.reasoning.mode === "passthrough" && !m.reasoning.default_level),
  reasoning_mode: m.reasoning.mode === "passthrough" && !m.reasoning.default_level ? blank.reasoning_mode : m.reasoning.mode,
  levels: rowsOf(Object.entries(m.reasoning.fragments ?? {}).map(([k, v]) => [k, Object.keys(v).length ? JSON.stringify(v, null, 1) : ""])),
  reasoning_default: m.reasoning.default_level ?? "",
  check_enabled: !!deployment?.chat_check,
  check_interval_ms: deployment?.chat_check?.interval_ms ?? blank.check_interval_ms,
  check_timeout_ms: deployment?.chat_check?.timeout_ms ?? blank.check_timeout_ms,
  check_unhealthy: deployment?.chat_check?.unhealthy_threshold ?? null,
  check_healthy: deployment?.chat_check?.healthy_threshold ?? null,
  };
};

/** An empty string is "not set"; anything else must be a JSON object without gateway-owned keys. */
function jsonObjectProblem(text: string, reserved: string[] = RESERVED): string | undefined {
  if (!text.trim()) return undefined;
  let value: unknown;
  try {
    value = JSON.parse(text);
  } catch {
    return "Not valid JSON";
  }
  if (typeof value !== "object" || value === null || Array.isArray(value)) return "Must be a JSON object";
  const taken = reserved.find((k) => k in value);
  return taken ? `Must not set "${taken}"` : undefined;
}

const parseObject = (text: string) => (text.trim() ? (JSON.parse(text) as Record<string, unknown>) : null);

/** A level row's own problem, or undefined. `others` are the other rows' names. */
function rowProblem(r: LevelRow, rows: LevelRow[]): { name?: string; json?: string } {
  const name = r.name.trim();
  const out: { name?: string; json?: string } = {};
  if (!LEVEL_NAME.test(name)) out.name = "Letters, digits, . _ - (max 32)";
  else if (rows.some((o) => o !== r && o.name.trim() === name)) out.name = "Already used";
  out.json = jsonObjectProblem(r.json);
  return out;
}
const levelsProblem = (rows: LevelRow[]) => {
  if (!rows.length) return "Add at least one level";
  if (rows.length > 16) return "At most 16 levels";
  const bad = rows.map((r) => rowProblem(r, rows)).find((p) => p.name || p.json);
  return bad ? (bad.name ?? bad.json) : undefined;
};

/** The API value; Off sends null so the client's reasoning_effort passes through untouched. */
function reasoning(v: Values) {
  if (!v.reasoning_on) return null;
  const fragments = v.reasoning_mode === "mapped" ? Object.fromEntries(v.levels.map((r) => [r.name.trim(), parseObject(r.json) ?? {}])) : null;
  return { mode: v.reasoning_mode, fragments, default_level: v.reasoning_mode === "strip" ? null : v.reasoning_default.trim() || null };
}

/** Prices are entered as USD per 1M tokens and stored as integer nano-USD per 1M tokens. */
/** What each type shows: token prices, an audio price, a per-request price, reasoning and output length, and a default body. */
const SHOWS: Record<ModelType, { out: boolean; audio: boolean; request: boolean; llm: boolean; body: boolean }> = {
  llm: { out: true, audio: false, request: false, llm: true, body: true },
  decision: { out: true, audio: false, request: false, llm: false, body: true },
  embedding: { out: false, audio: false, request: false, llm: false, body: true },
  transcription: { out: true, audio: true, request: false, llm: false, body: false },
  passthrough: { out: false, audio: false, request: true, llm: false, body: false },
};

/** A chosen type that is not llm hides reasoning, so its fields are not validated. */
const hidesReasoning = (v: Values) => !!v.model_type && !SHOWS[v.model_type].llm;

/** Settings of another type are sent as null so changing the type never leaves them behind. */
const body = (v: Values) => {
  const type = v.model_type as ModelType;
  const shows = SHOWS[type];
  return {
  model_type: type,
  name: v.name.trim(),
  price_input_nano_usd_per_mtok: usdToNano(v.price_in),
  price_output_nano_usd_per_mtok: shows.out ? usdToNano(v.price_out) : null,
  price_nano_usd_per_audio_second: shows.audio ? usdToNano(v.price_audio) : null,
  price_nano_usd_per_request: shows.request ? usdToNano(v.price_request) : null,
  max_input_tokens: v.max_input_tokens,
  max_output_tokens: shows.llm ? v.max_output_tokens : null,
  default_body: shows.body ? parseObject(v.default_body) : null,
  // Level names are free strings; schema.d.ts may still list the old literals.
  reasoning: shows.llm ? reasoning(v) : null,
  };
};

/** The header zone's deployment as the API takes it. */
const deploymentBody = (v: Values) => ({
  upstream_id: v.upstream_id,
  upstream_model: v.upstream_model.trim(),
  chat_check: v.check_enabled
    ? { interval_ms: v.check_interval_ms ?? 60000, timeout_ms: v.check_timeout_ms ?? 10000, unhealthy_threshold: v.check_unhealthy, healthy_threshold: v.check_healthy }
    : null,
});
const DEPLOY_FIELDS = ["deploy", "upstream_id", "upstream_model", "check_enabled", "check_interval_ms", "check_timeout_ms", "check_unhealthy", "check_healthy"] as const;
const deploymentChanged = (a: Values, b: Values) => DEPLOY_FIELDS.some((k) => a[k] !== b[k]);

/** Leaf field names of 422 messages mapped to form fields. */
const ALIAS = {
  price_input_nano_usd_per_mtok: "price_in",
  price_output_nano_usd_per_mtok: "price_out",
  price_nano_usd_per_audio_second: "price_audio",
  price_nano_usd_per_request: "price_request",
  model_type: "model_type",
  reasoning: "reasoning_mode",
  mode: "reasoning_mode",
  fragments: "levels",
  default_level: "reasoning_default",
  interval_ms: "check_interval_ms",
  timeout_ms: "check_timeout_ms",
  unhealthy_threshold: "check_unhealthy",
  healthy_threshold: "check_healthy",
} as const;

export function ModelEdit() {
  const { modelId } = useParams({ strict: false }) as { modelId?: string };
  const list = useModels();
  const { id: zone, zone: zoneRow } = useZone();
  const zoneLabel = zoneRow?.name || zone;
  const existing = modelId ? list.data?.find((m) => m.id === modelId) : undefined;
  if (modelId && list.isPending) return <PageLoading />;
  if (modelId && !existing) {
    return (
      <Alert variant="destructive">
        <AlertDescription>{list.error?.message ?? "Model not found."}</AlertDescription>
      </Alert>
    );
  }
  return <ModelForm key={`${existing?.id ?? "new"}@${zone}`} existing={existing} zone={zone} zoneLabel={zoneLabel} />;
}

function ModelForm({ existing, zone, zoneLabel }: { existing?: Model; zone: string; zoneLabel: string }) {
  const navigate = useNavigate();
  const { zones, setZone } = useZone();
  const allUpstreams = useUpstreams();
  const upstreams = { ...allUpstreams, data: allUpstreams.data?.filter((u) => u.zone === zone) };
  const upstreamName = useNames(upstreams.data);
  const initial = existing ? fromModel(existing, zone) : blank;
  const form = useForm<Values>(initial, {
    model_type: required("Type"),
    name: required("Name"),
    upstream_id: (x, all) => (all.deploy ? required("Upstream")(x) : undefined),
    upstream_model: (x, all) => (all.deploy ? required("Upstream model")(x) : undefined),
    // reasoning_effort has its own default below.
    default_body: (x, all) => (all.model_type && !SHOWS[all.model_type].body ? undefined : jsonObjectProblem(x, [...RESERVED, "reasoning_effort"])),
    levels: (x, all) => (hidesReasoning(all) ? undefined : all.reasoning_on && all.reasoning_mode === "mapped" ? levelsProblem(x) : undefined),
    reasoning_default: (x, all) => {
      if (hidesReasoning(all) || !all.reasoning_on || all.reasoning_mode === "strip") return undefined;
      if (all.reasoning_mode === "mapped") return x && !all.levels.some((r) => r.name.trim() === x) ? "This level is not in the list" : undefined;
      return !x.trim() || LEVEL_NAME.test(x.trim()) ? undefined : "Letters, digits, . _ - (max 32)";
    },
    check_interval_ms: (x, all) => (all.deploy && all.check_enabled && (x ?? 0) < 1000 ? "At least 1000 ms" : undefined),
    check_timeout_ms: (x, all) => (all.deploy && all.check_enabled && ((x ?? 0) < 1 || (x ?? 0) >= (all.check_interval_ms ?? 0)) ? "Must be above 0 and below the interval" : undefined),
  });
  const v = form.values;
  const shows = v.model_type ? SHOWS[v.model_type] : null;
  const dirty = JSON.stringify(v) !== JSON.stringify(initial);
  const selectedUpstream = upstreams.data?.find((u) => u.id === v.upstream_id);
  const savedDeployment = existing?.deployments?.find((d) => d.zone === zone);
  const otherDeployments = (existing?.deployments ?? []).filter((d) => d.zone !== zone);
  const savedUpstream = savedDeployment
    ? upstreams.data?.find((u) => u.id === savedDeployment.upstream_id)
    : undefined;
  const pluginMode = !!selectedUpstream?.auth || !!savedUpstream?.auth;
  const { defaultId, isLoading: zonesLoading } = useZone();
  const path = testPath({ saved: !!existing && !!savedDeployment && !dirty, plugin: pluginMode, zonesLoading: zonesLoading || zones.length === 0, defaultZone: zone === defaultId, thing: "model" });
  const saveFirst = path.kind === "blocked" ? (path.reason ?? undefined) : undefined;
  const test = useChatTest(v, existing?.id, path, upstreams.isPending, zone, !!savedDeployment);
  const renamed = !!existing && v.name.trim() !== existing.name;
  // The definition is saved first, then this zone's deployment is put or removed.
  // An upstream kind refused for the type is shown on the type when saving the definition, on the upstream when deploying.
  const onField = (field: keyof Values) => (e: unknown) => {
    throw e instanceof ApiError && e.code === "upstream_kind_incompatible" ? new ApiError(e.status, e.message, e.code, field) : e;
  };
  const save = useMut(async (x: Values) => {
    const model = existing
      ? await api.updateModel(existing.id, { ...body(x), keep_old_name_as_alias: renamed && x.keep_old_name_as_alias }).catch(onField("model_type"))
      : await api.createModel(body(x));
    if (x.deploy && (!existing || deploymentChanged(x, initial))) await api.putModelDeployment(model.id, zone, deploymentBody(x)).catch(onField("upstream_id"));
    else if (!x.deploy && savedDeployment) await api.deleteModelDeployment(model.id, zone);
    return model;
  }, existing ? "Model saved" : "Model created");
  // The upstream's own list feeds the picker; any name can still be typed.
  const offered = useQuery({ queryKey: ["upstream-models", v.upstream_id], queryFn: () => api.upstreamModels(v.upstream_id), enabled: !!v.upstream_id, retry: false, staleTime: 60_000 });
  const listed = offered.data?.models ?? [];
  // Choosing a listed model brings its lengths along; a custom name leaves them as they are.
  const pickModel = (name: string) => {
    form.set("upstream_model", name);
    const info = listed.find((m) => m.id === name);
    if (info?.max_input_tokens) form.set("max_input_tokens", info.max_input_tokens);
    if (info?.max_output_tokens) form.set("max_output_tokens", info.max_output_tokens);
  };
  const typed = v.upstream_model.trim();
  const modelOptions = [
    ...(typed && !listed.some((m) => m.id === typed) ? [{ value: typed, label: `Use “${typed}” (custom)` }] : []),
    ...listed.map((m) => ({ value: m.id, label: m.id })),
  ];
  const offeredCode = offered.error instanceof ApiError ? offered.error.code : undefined;
  const modelNote = offered.error
    ? offeredCode === "no_gateway_for_probe"
      ? "No connected gateway in this zone can fetch the upstream's models; type the name."
      : offeredCode === "probe_timeout"
        ? "The gateway did not answer when fetching the upstream's models; type the name."
        : `Could not list the upstream's models (${offered.error.message}); type the name.`
    : offered.isFetching
      ? "Loading the upstream's models…"
      : undefined;
  const applyPreset = (p: (typeof PRESETS)[number]) => {
    form.set("reasoning_mode", p.mode);
    form.set("levels", (p.rows ?? []).map(([name, json]) => newRow(name, json)));
    form.set("reasoning_default", p.level ?? "");
  };
  const setRow = (key: number, patch: Partial<LevelRow>) => form.set("levels", v.levels.map((r) => (r.key === key ? { ...r, ...patch } : r)));
  const levelNames = v.levels.map((r) => r.name.trim()).filter((n, i, all) => LEVEL_NAME.test(n) && all.indexOf(n) === i);

  return (
    <EditPage
      title={existing ? existing.name : `New model in ${zoneLabel}`}
      description={v.deploy && v.upstream_id && v.upstream_model.trim() ? `${upstreamName(v.upstream_id)}/${v.upstream_model.trim()} in ${zoneLabel}` : undefined}
      back="/models"
      backLabel="Models"
      dirty={dirty}
      submitLabel={existing ? "Save" : "Create"}
      actions={
        <>
          {savedDeployment && <HealthBadge health={savedDeployment.health} probe={savedDeployment.probe} />}
          {v.deploy && test.button}
          {v.deploy && test.hint && <HelpTip label="Test now" text={test.hint} />}
        </>
      }
      onSubmit={async () => {
        if (!form.validate()) return false;
        // A type refused because a router uses the model has no field of its own; show it on the type.
        const ok = await form.run(
          () =>
            save.mutateAsync(v).catch((e: unknown) => {
              throw e instanceof ApiError && e.code === "model_type_in_use" ? new ApiError(e.status, e.message, e.code, "model_type") : e;
            }),
          ALIAS,
        );
        if (ok === false) return false;
        await navigate({ to: "/models" });
      }}
    >
      {test.panel}

      <Section title="Model">
        <SelectField
          label="Type"
          value={v.model_type || undefined}
          onChange={(x) => form.set("model_type", x as ModelType)}
          options={MODEL_TYPES}
          error={form.errors.model_type}
          placeholder="Select a type…"
          hint="Fixes which endpoints may call this model; it cannot change while a router uses the model."
        />
        <TextField label="Name" value={v.name} onChange={(x) => form.set("name", x)} error={form.errors.name} autoFocus={!existing} hint="What clients send as model." />
        {renamed && <CheckField label="Keep old name as alias" checked={v.keep_old_name_as_alias} onChange={(c) => form.set("keep_old_name_as_alias", c)} />}
      </Section>

      <Section
        title={`Deployment in ${zoneLabel}`}
        hint="The upstream and upstream model that serve this model in the header zone; the definition above is the same in every zone. Off removes this zone's deployment."
        toggle={{ label: "Deploy in this zone", checked: v.deploy, onChange: (x) => form.set("deploy", x) }}
      >
        {v.deploy ? (
          <>
        <ComboboxField label="Upstream" value={v.upstream_id} onChange={(x) => form.set("upstream_id", x)} error={form.errors.upstream_id} options={(upstreams.data ?? []).map((u) => ({ value: u.id, label: u.name }))} />
        {saveFirst && (
          <p className="text-xs text-muted-foreground" data-testid="test-now-hint">
            {saveFirst}
          </p>
        )}
        <ComboboxField
          free
          label="Upstream model"
          value={v.upstream_model}
          onChange={(x) => pickModel(String(x))}
          error={form.errors.upstream_model}
          placeholder="meta-llama/Llama-3.1-8B-Instruct"
          options={modelOptions}
          note={modelNote}
        />
            <DeploymentCheck values={v} errors={form.errors} set={form.set} />
          </>
        ) : (
          <p className="text-sm text-muted-foreground" data-testid="not-deployed">
            Not deployed in {zoneLabel}: the gateways of this zone do not serve this model.
          </p>
        )}
      </Section>

      {otherDeployments.length > 0 && (
        <Section title="Deployments in other zones" hint="Read-only here; switch the header zone to change one.">
          <DataTable
            rows={otherDeployments}
            rowKey={(d) => d.zone}
            columns={[
              { key: "zone", header: "Zone", cell: (d) => <ZoneBadge zone={zones.find((z) => z.id === d.zone) ?? { id: d.zone, name: "", color: "gray" }} /> },
              { key: "upstream", header: "Upstream", cell: (d) => <code>{d.upstream_name}/{d.upstream_model}</code> },
              { key: "health", header: "Health", cell: (d) => <HealthBadge health={d.health} probe={d.probe} /> },
              {
                key: "switch",
                header: "",
                cell: (d) => (
                  <Button type="button" variant="outline" size="sm" onClick={() => setZone(d.zone)} aria-label={`Switch to zone ${d.zone}`}>
                    Switch to zone
                  </Button>
                ),
              },
            ]}
          />
        </Section>
      )}

      <Section title="Limits and pricing">
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <NumberField label="Input length (tokens)" value={v.max_input_tokens} onChange={(x) => form.set("max_input_tokens", x)} error={form.errors.max_input_tokens} min={1} placeholder="" />
          {shows?.llm && <NumberField label="Max output (tokens)" value={v.max_output_tokens} onChange={(x) => form.set("max_output_tokens", x)} error={form.errors.max_output_tokens} min={1} placeholder="" />}
          <NumberField label="Input price (USD / 1M tokens)" value={v.price_in} onChange={(x) => form.set("price_in", x)} error={form.errors.price_in} step="any" placeholder="0" />
          {shows?.out && <NumberField label="Output price (USD / 1M tokens)" value={v.price_out} onChange={(x) => form.set("price_out", x)} error={form.errors.price_out} step="any" placeholder="0" />}
          {shows?.audio && <NumberField label="Audio price (USD / second)" value={v.price_audio} onChange={(x) => form.set("price_audio", x)} error={form.errors.price_audio} step="any" placeholder="0" />}
          {shows?.request && <NumberField label="Price per request (USD)" value={v.price_request} onChange={(x) => form.set("price_request", x)} error={form.errors.price_request} step="any" placeholder="0" hint="Added to the input token price for each successful request; tokenize and detokenize calls are free." />}
        </div>
      </Section>

      {shows?.body && (
        <Section title="Default request body" hint="Merged into every request; fields the client sends win.">
          <JsonField label="JSON object" value={v.default_body} onChange={(x) => form.set("default_body", x)} error={form.errors.default_body} placeholder={'{\n  "temperature": 0.6,\n  "top_k": 20\n}'} rows={5} />
        </Section>
      )}

      {shows?.llm && <Section
        title="Reasoning effort"
        hint="Off forwards the client's reasoning_effort untouched; a mapped level with empty request fields sends nothing extra."
        toggle={{ label: "Handle reasoning effort", checked: v.reasoning_on, onChange: (x) => form.set("reasoning_on", x) }}
      >
        {v.reasoning_on && (
          <>
            <div className="flex flex-wrap gap-2">
              {PRESETS.map((p) => (
                <Button key={p.label} type="button" variant="outline" size="sm" onClick={() => applyPreset(p)}>
                  {p.label}
                </Button>
              ))}
            </div>
            <SelectField label="Mode" value={v.reasoning_mode} onChange={(x) => form.set("reasoning_mode", x as Mode)} options={MODES} error={form.errors.reasoning_mode} />
            {v.reasoning_mode === "mapped" && (
              <div className="flex flex-col gap-2" data-testid="reasoning-levels">
                {form.errors.levels && <p className="text-sm text-destructive">{form.errors.levels}</p>}
                {v.levels.length > 0 && (
                  <div className="hidden grid-cols-[10rem_1fr_2.25rem] gap-x-2 text-sm font-medium sm:grid">
                    <span>Level</span>
                    <span className="flex items-center gap-1">
                      Request fields
                      <HelpTip text="Empty request fields send nothing extra for that level." />
                    </span>
                  </div>
                )}
                {v.levels.map((r, i) => {
                  const problem = rowProblem(r, v.levels);
                  return (
                    <div key={r.key} className="grid grid-cols-[minmax(0,1fr)_auto] items-start gap-x-2 gap-y-1 sm:grid-cols-[10rem_minmax(0,1fr)_auto]">
                      <div className="col-start-1 row-start-1 flex min-w-0 flex-col gap-1">
                        <Input aria-label={`Level ${i + 1} name`} aria-invalid={!!r.name.trim() && !!problem.name} value={r.name} onChange={(e) => setRow(r.key, { name: e.target.value })} placeholder="level name" spellCheck={false} />
                        {r.name.trim() && problem.name && <p className="text-sm text-destructive">{problem.name}</p>}
                      </div>
                      <Button type="button" variant="ghost" size="icon" aria-label={`Remove level ${i + 1}`} className="col-start-2 row-start-1 sm:col-start-3" onClick={() => form.set("levels", v.levels.filter((o) => o.key !== r.key))}>
                        <Trash2Icon aria-hidden="true" />
                      </Button>
                      <div className="col-span-2 row-start-2 min-w-0 sm:col-span-1 sm:col-start-2 sm:row-start-1">
                        <JsonField label={`Level ${i + 1} fields`} hideLabel value={r.json} onChange={(x) => setRow(r.key, { json: x })} error={problem.json} placeholder="JSON object" rows={1} />
                      </div>
                    </div>
                  );
                })}
                <div>
                  <Button type="button" variant="outline" size="sm" onClick={() => form.set("levels", [...v.levels, newRow()])} disabled={v.levels.length >= 16}>
                    <PlusIcon aria-hidden="true" />
                    Add level
                  </Button>
                </div>
              </div>
            )}
            {v.reasoning_mode === "mapped" && (
              <SelectField
                label="Default level"
                value={v.reasoning_default || undefined}
                onChange={(x) => form.set("reasoning_default", x)}
                unset={{ label: "Not set", onSelect: () => form.set("reasoning_default", "") }}
                options={levelNames.map((l) => ({ value: l, label: l }))}
                error={form.errors.reasoning_default}
                hint="Used when the client sends no reasoning_effort."
              />
            )}
            {v.reasoning_mode === "passthrough" && (
              <TextField label="Default level" value={v.reasoning_default} onChange={(x) => form.set("reasoning_default", x)} error={form.errors.reasoning_default} placeholder="medium" hint="Used when the client sends no reasoning_effort." />
            )}
          </>
        )}
      </Section>}

      {existing && <UsedBy model={existing} />}
      {existing && <GuardrailSection zone={zone} zoneLabel={zoneLabel} nameId={existing.id} />}
    </EditPage>
  );
}

/** The periodic check of this zone's deployment. */
function DeploymentCheck({ values: v, errors, set }: { values: Values; errors: Partial<Record<keyof Values, string>>; set: <K extends keyof Values>(k: K, value: Values[K]) => void }) {
  return (
    <div className="flex flex-col gap-3 rounded-lg border border-dashed p-3">
      <SwitchField label="Check periodically" checked={v.check_enabled} onChange={(x) => set("check_enabled", x)} hint="While on, each gateway of this zone sends a short request of this model's type on this schedule, which the upstream may bill, and a failing model gets no traffic if another candidate is available." />
      {v.check_enabled && (
        <div className="grid grid-cols-[repeat(auto-fit,minmax(150px,1fr))] gap-3">
          <NumberField label="Interval (ms)" value={v.check_interval_ms} onChange={(x) => set("check_interval_ms", x)} error={errors.check_interval_ms} min={1000} placeholder="60000" />
          <NumberField label="Timeout (ms)" value={v.check_timeout_ms} onChange={(x) => set("check_timeout_ms", x)} error={errors.check_timeout_ms} min={1} placeholder="10000" />
          <NumberField label="Failures to mark down" value={v.check_unhealthy} onChange={(x) => set("check_unhealthy", x)} error={errors.check_unhealthy} min={1} placeholder="3" />
          <NumberField label="Successes to mark up" value={v.check_healthy} onChange={(x) => set("check_healthy", x)} error={errors.check_healthy} min={1} placeholder="1" />
        </div>
      )}
    </div>
  );
}

const CREDENTIAL: Record<ModelTest["credential"], string> = {
  plugin: "Sent with the saved auth plugin.",
  stored: "Sent with the upstream's stored key.",
  env: "Sent with the variable from the control plane's environment.",
  env_unset: "The upstream's variable is not set on the control plane, so this test sent no key; gateways use their own environment.",
  none: "Sent without a key.",
};
/**
 * One probe request now. A saved, unmodified deployment is probed by a gateway of the zone; a form
 * that differs is probed directly by the control plane, in the default zone and without an auth
 * plugin only, so elsewhere the button waits for a save.
 */
function useChatTest(values: Values, modelId: string | undefined, path: TestPath, upstreamsPending: boolean, zone: string, deployed: boolean) {
  const saveReason = path.kind === "blocked" ? (path.reason ?? undefined) : undefined;
  const [result, setResult] = useState<ModelTest | null>(null);
  const qc = useQueryClient();
  const run = useMutation({
    // The control plane keeps the result on the saved model only when the form matches it.
    onSettled: () => modelId && void qc.invalidateQueries({ queryKey: ["models"] }),
    mutationFn: () => {
      if (path.kind === "saved") return api.testDeployment(modelId!, zone);
      if (path.kind === "blocked") throw new Error(saveReason ?? "Save the model first.");
      let defaultBody: Record<string, unknown> | null = null;
      try {
        defaultBody = values.model_type && SHOWS[values.model_type].body ? parseObject(values.default_body) : null;
      } catch {
        // An invalid body is flagged on the field; test without it.
      }
      // A form test is kept on the saved deployment only when one exists.
      return api.testModel({ model_type: values.model_type as ModelType, upstream_id: values.upstream_id, upstream_model: values.upstream_model.trim(), default_body: defaultBody, model_id: deployed ? modelId : undefined, zone });
    },
  });
  useEffect(() => {
    setResult(null);
    run.reset();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [modelId, path.kind, values.model_type, values.upstream_id]);
  const missing = upstreamsPending
    ? "Loading the upstream…"
    : path.kind === "blocked"
      ? (path.reason ?? "Loading the zones…")
      : path.kind === "saved"
        ? null
        : !values.model_type
          ? "Pick the type first."
          : !values.upstream_id
            ? "Pick the upstream first."
            : !values.upstream_model.trim()
              ? "Enter the upstream model first."
              : null;
  // Passed here, not in useMutation: reset() drops it, so a late answer never shows on a changed form.
  const start = () => run.mutate(undefined, { onSuccess: setResult });
  const button = (
    <Button type="button" variant="outline" size="sm" title={missing ?? undefined} disabled={!!missing || run.isPending} onClick={start}>
      {run.isPending ? "Testing…" : "Test now"}
    </Button>
  );
  const panel = (run.error || result) && (
    <div className="flex flex-col gap-2 rounded-lg border border-dashed p-3">
      {run.error && (
        <p className="text-sm text-destructive" data-testid="model-test-error">
          {savedTestError(run.error)}
        </p>
      )}
      {result && <p className={result.credential === "env_unset" ? "text-sm text-destructive" : "text-sm text-muted-foreground"}>{result.probe.gateway_id ? gatewayCredentialText(result.probe.gateway_id, result.credential) : CREDENTIAL[result.credential]}</p>}
      {result && (
        <DescriptionList data-testid="model-test-result">
          <ProbeRow label={typeLabel(values.model_type as ModelType)} probe={result.probe} />
          {result.reply !== null && (
            <>
              <DescriptionTerm>Reply</DescriptionTerm>
              <DescriptionDetails className="min-w-0 break-words">{result.reply || <span className="text-muted-foreground">(empty)</span>}</DescriptionDetails>
            </>
          )}
        </DescriptionList>
      )}
      {result && probeErrorText(result.probe.error) && (
        <p className="text-sm text-destructive" data-testid="model-probe-error">
          {probeErrorText(result.probe.error)}
        </p>
      )}
    </div>
  );
  return { button, hint: saveReason, panel };
}

function JsonField({ label, hideLabel, value, onChange, error, placeholder, rows }: { label: string; hideLabel?: boolean; value: string; onChange: (v: string) => void; error?: string; placeholder?: string; rows: number }) {
  const control = (p: { id?: string; "aria-invalid"?: boolean; "aria-describedby"?: string }) => (
    <Textarea {...p} aria-label={hideLabel ? label : undefined} value={value} onChange={(e) => onChange(e.target.value)} placeholder={placeholder} rows={rows} spellCheck={false} className="min-h-9 font-mono text-xs [overflow-wrap:anywhere]" />
  );
  if (hideLabel) {
    return (
      <div className="flex min-w-0 flex-col gap-1">
        {control({ "aria-invalid": !!error })}
        {error && <p className="text-sm text-destructive">{error}</p>}
      </div>
    );
  }
  return (
    <Field label={label} error={error}>
      {control}
    </Field>
  );
}

function UsedBy({ model }: { model: Model }) {
  const routers = useRouters();
  const aliases = useAliases();
  const used = usedBy(model, routers.data ?? [], aliases.data ?? []);
  return (
    <Section title="Used by">
      {!used.routers.length && !used.aliases.length ? (
        <p className="text-sm text-muted-foreground">No router or alias uses this model.</p>
      ) : (
        <div className="flex flex-wrap gap-1">
          {used.routers.map((n) => (
            <Badge key={`r-${n}`} tone="info">
              {n}
            </Badge>
          ))}
          {used.aliases.map((n) => (
            <Badge key={`a-${n}`}>↳ {n}</Badge>
          ))}
        </div>
      )}
    </Section>
  );
}
