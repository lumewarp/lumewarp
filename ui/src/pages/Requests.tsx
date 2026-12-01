import { useQuery } from "@tanstack/react-query";
import { useSearch } from "@tanstack/react-router";
import { CheckIcon, CopyIcon } from "lucide-react";
import { useState, type MouseEvent } from "react";

import { api, type RequestRow, type RequestsQuery, type Schemas } from "../api";
import { Badge, fmtUsd, PageHeader } from "../components/Bits";
import { NumberField, SelectField, TextField } from "../components/Form";
import { FilterBar } from "../components/FilterBar";
import { GUARDRAIL_ACTIONS, GuardrailActionBadge, guardrailActionLabel } from "../components/Guardrails";
import { DataTable, useCursorPaging } from "../components/Table";
import { Button } from "../components/ui/button";
import { CatalogFilter } from "../components/CatalogPicker";
import { ComboboxField } from "../components/ui/combobox-field";
import { useCan, useMe, useNames, useTeamDirectory, useTeams, useZoneFilter } from "../hooks";
import { ZoneBadge } from "../zone";
import { fromLocalInput, localDayBounds, toLocalInput } from "../lib/days";
import type { RequestsSearch } from "../lib/requests";
import { OUTCOME_TONE, outcomeLabel, RequestDetail, StatusBadge } from "./RequestDetail";
import { KeyPill } from "../components/KeyPill";

const KINDS: { value: Schemas["TrafficKind"]; label: string }[] = [
  { value: "llm", label: "LLM" },
  { value: "mcp", label: "MCP" },
  { value: "a2a", label: "A2A" },
];

const OUTCOMES: { value: Schemas["RequestOutcome"] | ""; label: string }[] = [
  { value: "", label: "Any outcome" },
  { value: "completed", label: "Completed" },
  { value: "client_cancelled", label: "Client cancelled" },
  { value: "upstream_error", label: "Upstream error" },
  { value: "rejected", label: "Rejected" },
  { value: "unspecified", label: "Unspecified" },
];

const GUARDRAIL_FILTERS: { value: string; label: string }[] = [
  { value: "", label: "Any" },
  { value: "any", label: "Any guardrail action" },
  ...GUARDRAIL_ACTIONS.map((action) => ({ value: action, label: guardrailActionLabel(action) })),
];

/** A short local timestamp. */
const fmtWhen = (iso: string) => new Date(iso).toLocaleString(undefined, { dateStyle: "short", timeStyle: "short" });

interface Filters {
  kind: Schemas["TrafficKind"];
  teamId: string;
  keyId: string;
  /** `user:<id>` or `sa:<id>`; empty means every owner. */
  owner: string;
  requested: string;
  model: string;
  alias: string;
  router: string;
  status: number | null;
  outcome: Schemas["RequestOutcome"] | "";
  errorCode: string;
  guardrail: string;
  from: string;
  to: string;
  requestId: string;
}

/**
 * A URL value as a local `datetime-local` value: an ISO instant shows in local time, and a bare day
 * (an older link) is that local day, from midnight to its last minute.
 */
const inputOf = (value: string | undefined, edge: "from" | "to") => {
  if (!value) return "";
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return toLocalInput(value);
  const day = localDayBounds(value).from;
  return edge === "from" ? toLocalInput(day) : toLocalInput(new Date(day.getFullYear(), day.getMonth(), day.getDate(), 23, 59));
};

const initialFilters = (search: RequestsSearch): Filters => ({
  kind: search.kind === "mcp" || search.kind === "a2a" ? search.kind : "llm",
  teamId: search.team_id ?? "",
  keyId: search.key_id ?? "",
  owner: search.user_id ? `user:${search.user_id}` : search.service_account_id ? `sa:${search.service_account_id}` : "",
  requested: search.requested ?? "",
  model: search.model ?? "",
  alias: search.alias ?? "",
  router: search.router ?? "",
  status: search.status && /^\d+$/.test(search.status) ? Number(search.status) : null,
  outcome: OUTCOMES.some((item) => item.value !== "" && item.value === search.outcome) ? (search.outcome as Schemas["RequestOutcome"]) : "",
  errorCode: search.error_code ?? "",
  guardrail: GUARDRAIL_FILTERS.some((item) => item.value !== "" && item.value === search.guardrail) ? search.guardrail! : "",
  from: inputOf(search.from, "from"),
  to: inputOf(search.to, "to"),
  requestId: search.request_id ?? "",
});

const trimmed = (value: string) => value.trim() || undefined;

/** The API query: the range is local time; the To minute is included, so the exclusive end is a minute later. */
const endOf = (value: string) => {
  const instant = fromLocalInput(value);
  return instant ? new Date(Date.parse(instant) + 60_000).toISOString() : undefined;
};

function queryOf(filters: Filters, cursor: string | undefined, routing: boolean, zone: string | undefined): RequestsQuery {
  return {
    zone,
    kind: filters.kind,
    team_id: filters.teamId || undefined,
    key_id: filters.keyId || undefined,
    user_id: filters.owner.startsWith("user:") ? filters.owner.slice("user:".length) : undefined,
    service_account_id: filters.owner.startsWith("sa:") ? filters.owner.slice("sa:".length) : undefined,
    requested: trimmed(filters.requested),
    // Routing filters answer 403 for anyone but an installation admin: never sent.
    model: routing ? trimmed(filters.model) : undefined,
    alias: routing ? trimmed(filters.alias) : undefined,
    router: routing ? trimmed(filters.router) : undefined,
    status: filters.status ?? undefined,
    outcome: filters.outcome || undefined,
    error_code: trimmed(filters.errorCode),
    guardrail: filters.guardrail || undefined,
    request_id: trimmed(filters.requestId),
    from: fromLocalInput(filters.from) || undefined,
    to: endOf(filters.to),
    cursor,
  };
}

/**
 * The request log: one row per gateway request, newest first. It is not the audit log (administrative
 * changes) and stores no prompt or response content; the request id finds the details in OTel.
 */
export function Requests() {
  const search = useSearch({ strict: false }) as RequestsSearch;
  const [filters, setFilters] = useState<Filters>(() => initialFilters(search));
  const zone = useZoneFilter();
  // A cursor belongs to one set of filters and zone: any change starts at the first page.
  const { cursor, paging } = useCursorPaging(JSON.stringify([filters, zone.value]));
  const [selected, setSelected] = useState<RequestRow | null>(null);
  const teams = useTeams();
  const perms = useCan();
  const me = useMe();
  const administered = (teams.data ?? []).filter((team) => perms.teamAdmin(team.id));
  const directoryEnabled = administered.length > 0;
  const directory = useTeamDirectory(administered, directoryEnabled);
  const teamName = useNames(teams.data);
  const memberName = useNames(directory.data?.members.map((member) => ({ id: member.user_id, name: member.email })));
  const accountName = useNames(directory.data?.serviceAccounts);

  const keys = useQuery({
    queryKey: ["team-keys", filters.teamId, zone.param ?? "all"],
    queryFn: () => api.teamKeys(filters.teamId, zone.param),
    enabled: !!filters.teamId,
  });
  const ownersEnabled = !!filters.teamId && perms.teamAdmin(filters.teamId);
  const members = useQuery({
    queryKey: ["members", filters.teamId],
    queryFn: () => api.members(filters.teamId),
    enabled: ownersEnabled,
  });
  const accounts = useQuery({
    queryKey: ["service-accounts", filters.teamId],
    queryFn: () => api.serviceAccounts(filters.teamId),
    enabled: ownersEnabled,
  });

  const query = useQuery({
    queryKey: ["requests", filters, cursor, perms.canReadRouting, zone.param ?? "all"],
    queryFn: () => api.requests(queryOf(filters, cursor, perms.canReadRouting, zone.param)),
  });

  const change = (patch: Partial<Filters>) =>
    setFilters((current) => {
      const next = { ...current, ...patch };
      // A team changes what its keys and owners mean; the filters built for the old team do not carry.
      if (patch.teamId !== undefined && patch.teamId !== current.teamId) {
        next.keyId = "";
        next.owner = "";
      }
      return next;
    });

  const next = query.data?.next_cursor ?? undefined;
  const keyOptions = [
    { value: "", label: "All keys" },
    ...(keys.data ?? []).map((key) => ({
      value: key.id,
      label:
        key.owner_kind === "service_account"
          ? `${key.service_account_name ?? "Service account"} / ${key.name}`
          : `${key.name} · ${key.display_prefix}…`,
    })),
    ...(filters.keyId && !keys.data?.some((key) => key.id === filters.keyId)
      ? [{ value: filters.keyId, label: "Selected key" }]
      : []),
  ];
  const ownerOptions = [
    { value: "", label: "All owners" },
    ...(members.data ?? []).map((member) => ({ value: `user:${member.user_id}`, label: member.email })),
    ...(accounts.data ?? []).map((account) => ({ value: `sa:${account.id}`, label: `Service account: ${account.name}` })),
    ...(filters.owner && !ownersEnabled ? [{ value: filters.owner, label: "Selected owner" }] : []),
  ];

  const ownerLabel = (row: RequestRow) => {
    if (row.owner_kind === "service_account") return accountName(row.owner_id);
    if (row.owner_id === me.data?.user_id) return me.data.email ?? "You";
    return directoryEnabled ? memberName(row.owner_id) : row.owner_id.slice(0, 8);
  };
  const personName = (id: string) =>
    id === me.data?.user_id ? (me.data.email ?? "You") : directoryEnabled ? memberName(id) : id.slice(0, 8);

  const extraActive = [
    filters.kind !== "llm",
    !!filters.owner,
    perms.canReadRouting && !!filters.alias,
    perms.canReadRouting && !!filters.router,
    filters.status !== null,
    !!filters.outcome,
    !!filters.errorCode,
    !!filters.guardrail,
    !!filters.requestId,
  ].filter(Boolean).length;
  const clearExtra = () =>
    change({ kind: "llm", owner: "", alias: "", router: "", status: null, outcome: "", errorCode: "", guardrail: "", requestId: "" });

  return (
    <>
      <PageHeader title="Requests" hint="No prompt or response content is stored; copy a request id to look it up in OTel." />
      <FilterBar
        testId="request-filters"
        className={perms.canReadRouting ? "2xl:grid-cols-[13rem_13rem_repeat(5,minmax(0,1fr))_auto]" : "2xl:grid-cols-[13rem_13rem_repeat(4,minmax(0,1fr))_auto]"}
        more={{
          active: extraActive,
          onClear: clearExtra,
          children: (
            <>
              <SelectField label="Kind" value={filters.kind} onChange={(value) => change({ kind: value as Schemas["TrafficKind"] })} options={KINDS} />
              {ownersEnabled && <ComboboxField label="Owner" value={filters.owner} onChange={(value) => change({ owner: value })} options={ownerOptions} />}
              {perms.canReadRouting && (
                <>
                  <CatalogFilter free kinds={["alias"]} label="Alias" value={filters.alias} onChange={(value) => change({ alias: value })} placeholder="Any alias" />
                  <CatalogFilter free kinds={["router"]} label="Router" value={filters.router} onChange={(value) => change({ router: value })} placeholder="Any router" />
                </>
              )}
              <div className="grid grid-cols-2 gap-3">
                <NumberField label="Status" value={filters.status} onChange={(value) => change({ status: value })} min={100} placeholder="Any" />
                <SelectField label="Outcome" value={filters.outcome} onChange={(value) => change({ outcome: value as Filters["outcome"] })} options={OUTCOMES} />
              </div>
              <div className="grid grid-cols-2 gap-3">
                <TextField label="Error code" value={filters.errorCode} onChange={(value) => change({ errorCode: value })} placeholder="Any code" hint="The gateway's own error code, or upstream_ and the status of an error the upstream answered with." />
                <SelectField label="Guardrail" value={filters.guardrail} onChange={(value) => change({ guardrail: value })} options={GUARDRAIL_FILTERS} />
              </div>
              <TextField label="Request id" value={filters.requestId} onChange={(value) => change({ requestId: value })} placeholder="Full request id" />
            </>
          ),
        }}
      >
        <TextField label="From" type="datetime-local" value={filters.from} onChange={(value) => change({ from: value })} hint="Empty starts 24 hours ago; times are in your browser's time zone." />
        <TextField label="To" type="datetime-local" value={filters.to} onChange={(value) => change({ to: value })} hint="Includes the chosen minute; empty ends now." />
        <ComboboxField
          label="Team"
          value={filters.teamId}
          onChange={(value) => change({ teamId: value })}
          options={[{ value: "", label: "All teams" }, ...(teams.data ?? []).map((team) => ({ value: team.id, label: team.name }))]}
        />
        <SelectField label="Zone" value={zone.value} onChange={zone.set} options={zone.options} />
        <ComboboxField
          label="Key"
          value={filters.keyId}
          onChange={(value) => change({ keyId: value })}
          options={keyOptions}
          disabled={!filters.teamId}
          placeholder={!filters.teamId ? "Choose a team first" : undefined}
        />
        <CatalogFilter free label="Requested" value={filters.requested} onChange={(value) => change({ requested: value })} placeholder="Any name" />
        {perms.canReadRouting && <CatalogFilter free kinds={["model"]} label="Resolved" value={filters.model} onChange={(value) => change({ model: value })} placeholder="Any model" />}
      </FilterBar>
      <DataTable
        rows={query.data?.items}
        loading={query.isPending || teams.isPending || (directoryEnabled && directory.isPending)}
        error={query.error ?? teams.error ?? (directoryEnabled ? directory.error : null)}
        onRetry={() => void query.refetch()}
        rowKey={(row) => row.request_id}
        onRowClick={setSelected}
        selectedKey={selected?.request_id}
        empty="No requests in this range."
        paging={paging(next, query.isFetching)}
        columns={[
          {
            key: "date",
            header: "Date",
            cell: (row) => (
              <span className="whitespace-nowrap text-muted-foreground">{fmtWhen(row.ts)}</span>
            ),
          },
          {
            key: "status",
            header: "Status",
            cell: (row) => (
              <span className="flex flex-wrap items-center gap-1" data-testid="request-status">
                <StatusBadge status={row.status} />
                {row.outcome !== "completed" && <Badge tone={OUTCOME_TONE[row.outcome]}>{outcomeLabel(row.outcome)}</Badge>}
                {row.error_code && (
                  <code className="text-xs text-muted-foreground" data-testid="request-error-code">
                    {row.error_code}
                  </code>
                )}
              </span>
            ),
          },
          {
            key: "requested",
            header: "Requested",
            cell: (row) => (
              <Button
                type="button"
                variant="link"
                className="h-auto p-0 text-left font-semibold whitespace-normal text-foreground [overflow-wrap:anywhere]"
                data-testid="request-requested"
                onClick={(event) => {
                  event.stopPropagation();
                  setSelected(row);
                }}
              >
                {row.requested || row.endpoint || "—"}
              </Button>
            ),
          },
          ...(zone.all
            ? [
                {
                  key: "zone",
                  header: "Zone",
                  hideBelow: "sm" as const,
                  cell: (row: RequestRow) => {
                    const z = zone.zones.find((item) => item.name === row.zone);
                    return z ? <ZoneBadge zone={z} /> : <span className="text-muted-foreground">{row.zone}</span>;
                  },
                },
              ]
            : []),
          ...(perms.canReadRouting ? [{ key: "resolved", header: "Resolved", cell: (row: RequestRow) => <Resolved row={row} /> }] : []),
          {
            key: "key",
            header: "Key",
            hideBelow: "sm",
            cell: (row) => (
              <KeyPill keyRef={row.key} fallbackId={row.key_id} owner={row.owner_kind === "user" ? ownerLabel(row) : undefined} />
            ),
          },
          {
            key: "guardrail",
            header: "Guardrail",
            hideBelow: "md",
            cell: (row) =>
              row.guardrail_action ? (
                <span className="flex min-w-0 flex-wrap items-center gap-1.5">
                  <GuardrailActionBadge action={row.guardrail_action} />
                  {row.guardrail_name && <span className="[overflow-wrap:anywhere]">{row.guardrail_name}</span>}
                </span>
              ) : (
                <span className="text-muted-foreground">—</span>
              ),
          },
          {
            key: "tokens",
            header: "Tokens",
            align: "right",
            hideBelow: "sm",
            cell: (row) => (
              <span className="whitespace-nowrap">
                {(row.prompt_tokens + row.completion_tokens).toLocaleString()}
                <span className="text-muted-foreground">
                  {" "}({row.prompt_tokens.toLocaleString()}+{row.completion_tokens.toLocaleString()})
                </span>
              </span>
            ),
          },
          {
            key: "cost",
            header: "Cost",
            align: "right",
            cell: (row) => fmtUsd(row.cost_nano_usd),
          },
        ]}
      />
      <RequestDetail
        row={selected}
        onClose={() => setSelected(null)}
        team={selected ? teamName(selected.team_id) : ""}
        owner={selected ? ownerLabel(selected) : ""}
        playgroundUser={selected?.playground_user_id ? personName(selected.playground_user_id) : null}
        requestId={selected ? <RequestId id={selected.request_id} /> : null}
      />
    </>
  );
}

/**
 * The name the request resolved to: the model that served it. How it got there is in the detail sheet.
 */
function Resolved({ row }: { row: RequestRow }) {
  return (
    <span className="flex flex-wrap items-center gap-1" data-testid="request-chain">
      <span className="[overflow-wrap:anywhere]">{row.model || "—"}</span>
      {row.fallback && <Badge tone="warn">fallback</Badge>}
    </span>
  );
}

/** Copies the gateway request id for an OTel lookup; shown in the detail sheet. */
function RequestId({ id }: { id: string }) {
  const [copied, setCopied] = useState(false);
  const copy = async (event: MouseEvent) => {
    event.stopPropagation();
    try {
      await navigator.clipboard.writeText(id);
      setCopied(true);
    } catch {
      // Clipboard blocked: the id is shown in full in the detail sheet.
    }
  };
  return (
    <span className="inline-flex items-center">
      <Button
        type="button"
        variant="ghost"
        size="icon"
        className="size-6"
        aria-label={copied ? "Copied request id" : "Copy request id"}
        onClick={(event) => void copy(event)}
      >
        {copied ? <CheckIcon aria-hidden="true" /> : <CopyIcon aria-hidden="true" />}
      </Button>
    </span>
  );
}

