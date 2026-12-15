import { useQuery } from "@tanstack/react-query";
import { useMemo, useState } from "react";

import { api, type Member, type ServiceAccount, type TeamAny } from "../api";
import { fmtUsd } from "../components/Bits";
import { SelectField } from "../components/Form";
import { DataTable } from "../components/Table";
import { Card } from "../components/ui/card";
import { HelpTip } from "../components/ui/help-tip";
import { useCan, useMe } from "../hooks";
import { useZone } from "../zone";
import { usageDimensionColumns } from "./Usage";

/** Resolve a key or usage owner (user or service account) to a display name. */
export function ownerLabelOf(
  kind: string | null | undefined,
  id: string | null | undefined,
  {
    members,
    accounts,
    me,
  }: {
    members: Member[] | undefined;
    accounts: ServiceAccount[] | undefined;
    me: { user_id?: string | null; email?: string | null } | undefined;
  },
) {
  if (!id) return "—";
  if (kind === "service_account") {
    return accounts?.find((account) => account.id === id)?.name ?? id.slice(0, 8);
  }
  return (
    members?.find((member) => member.user_id === id)?.email ??
    (id === me?.user_id ? me?.email : undefined) ??
    id.slice(0, 8)
  );
}

function Metric({ label, value }: { label: string; value: string }) {
  return (
    <Card className="gap-0 p-3.5">
      <div className="text-muted-foreground">{label}</div>
      <div className="text-2xl font-bold tabular-nums">{value}</div>
    </Card>
  );
}

export function TeamUsage({ team }: { team: TeamAny }) {
  const perms = useCan();
  const me = useMe();
  const isAdmin = perms.teamAdmin(team.id, team.org_id);
  const [groupBy, setGroupBy] = useState("owner");
  const members = useQuery({ queryKey: ["members", team.id], queryFn: () => api.members(team.id), enabled: isAdmin });
  const accounts = useQuery({ queryKey: ["service-accounts", team.id], queryFn: () => api.serviceAccounts(team.id), enabled: isAdmin });
  const zoneState = useZone();
  const zone = zoneState.id;
  const zoneLabel = zoneState.zone?.name || zone;
  const usage = useQuery({
    queryKey: ["usage", team.id, groupBy, zone],
    queryFn: () => api.usage({ team_id: team.id, group_by: groupBy, zone, kind: "llm" }),
  });

  const totals = useMemo(
    () =>
      (usage.data ?? []).reduce(
        (acc, row) => ({
          requests: acc.requests + row.requests,
          tokens: acc.tokens + row.total_tokens,
          cost: acc.cost + row.cost_nano_usd,
        }),
        { requests: 0, tokens: 0, cost: 0 },
      ),
    [usage.data],
  );

  const dims = groupBy.split(",");
  const dimensionColumns = usageDimensionColumns(dims, {
    groupBy,
    ownerLabel: (kind, id) => ownerLabelOf(kind, id, { members: members.data, accounts: accounts.data, me: me.data }),
  });

  return (
    <>
      <div className="mb-3 flex flex-wrap items-center justify-between gap-3">
        <h2 className="m-0 flex items-center gap-1">
          Usage this month
          <HelpTip label="Usage this month" text="Usage follows the current UTC month for the selected zone." />
        </h2>
        <div className="grid grid-cols-[repeat(auto-fit,minmax(180px,1fr))] gap-3">
          <SelectField
            label="Group by"
            value={groupBy}
            onChange={setGroupBy}
            options={[
              { value: "owner", label: "Owner" },
              { value: "key", label: "Key" },
              { value: "day,requested", label: "Day × requested name" },
            ]}
          />
        </div>
      </div>
      <div className="mb-4 grid grid-cols-[repeat(auto-fit,minmax(160px,1fr))] gap-3">
        <Metric label="Requests" value={totals.requests.toLocaleString()} />
        <Metric label="Total tokens" value={totals.tokens.toLocaleString()} />
        <Metric label="Spend" value={fmtUsd(totals.cost)} />
      </div>
      <DataTable
        rows={usage.data}
        loading={usage.isPending || (isAdmin && (members.isPending || accounts.isPending))}
        error={usage.error ?? (isAdmin ? (members.error ?? accounts.error) : null)}
        onRetry={() => {
          void usage.refetch();
          if (isAdmin) {
            void members.refetch();
            void accounts.refetch();
          }
        }}
        rowKey={(row) => [row.date, row.requested, row.owner_kind, row.owner_id, row.key_id].join("|")}
        empty={`No usage for this team in ${zoneLabel}.`}
        columns={[
          ...dimensionColumns,
          { key: "requests", header: "Requests", align: "right", sort: (a, b) => a.requests - b.requests, cell: (row) => row.requests.toLocaleString() },
          { key: "tokens", header: "Tokens", align: "right", sort: (a, b) => a.total_tokens - b.total_tokens, cell: (row) => row.total_tokens.toLocaleString() },
          { key: "cost", header: "Spend", align: "right", sort: (a, b) => a.cost_nano_usd - b.cost_nano_usd, cell: (row) => fmtUsd(row.cost_nano_usd) },
        ]}
      />
    </>
  );
}
