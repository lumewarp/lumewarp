import { Link, useNavigate } from "@tanstack/react-router";
import { useState } from "react";
import { api, hasPolicy, type TeamAny } from "../api";
import { PageHeader } from "../components/Bits";
import { ConfirmDialog } from "../components/Confirm";
import { FormDialog, NumberField, required, SelectField, TextField, useForm } from "../components/Form";
import { AccessSummary, blankPolicy, LimitsSummary, limitsChanged, PolicyFields, policyBody, POLICY_ALIAS, saveZoneLimits, type PolicyValues } from "../components/Policy";
import { Alert, AlertDescription } from "../components/ui/alert";
import { Button } from "../components/ui/button";
import { useToast } from "../components/Toast";
import { useZone } from "../zone";
import { CreateButton, RowActions } from "../components/RowActions";
import { DataTable } from "../components/Table";
import { useCan, useMut, useNames, useOrgs, useTeams } from "../hooks";
import { fmtLifetime } from "./keyText";

type Values = PolicyValues & {
  name: string;
  org_id: string;
  max_keys_per_member: number | null;
  max_member_key_lifetime_seconds: number | null;
};
const blank: Values = {
  name: "",
  org_id: "",
  max_keys_per_member: null,
  max_member_key_lifetime_seconds: null,
  ...blankPolicy(true),
};

export function Teams() {
  const perms = useCan();
  const navigate = useNavigate();
  const toast = useToast();
  const teams = useTeams();
  // Team creation is org level. With exactly one org the dialog picks it; several orgs
  // need an explicit choice. The org layer (the column) is hidden for a single-org
  // installation, except on the Orgs page itself.
  const orgs = useOrgs(perms.canCreateTeam);
  const showOrg = perms.isOrgAdmin && (orgs.data?.length ?? 0) > 1;
  const orgName = useNames(orgs.data);
  // The list only creates teams; a team is edited on its own page.
  const [creating, setCreating] = useState(false);
  const [deleting, setDeleting] = useState<TeamAny | null>(null);
  const form = useForm<Values>(blank, { name: required("Name") });
  const zoneState = useZone();
  const zone = zoneState.id;
  const zoneLabel = zoneState.zone?.name || zone;
  const create = useMut(
    async (v: Values) => {
      const saved = await api.createTeam({
        org_id: v.org_id || orgs.data?.[0]?.id || "",
        name: v.name,
        max_keys_per_member: v.max_keys_per_member,
        max_member_key_lifetime_seconds: v.max_member_key_lifetime_seconds,
        ...policyBody(v),
      });
      if (limitsChanged(blank, v)) {
        try {
          await saveZoneLimits(zone, { team_id: saved.id }, v);
        } catch (error) {
          // The team exists: say so and open its page, where the limits can be set again.
          toast("error", `Team created, but its limits were not saved: ${error instanceof Error ? error.message : "request failed"}`);
          void navigate({ to: "/teams/$teamId", params: { teamId: saved.id } });
        }
      }
      return saved;
    },
    "Team created",
  );
  const remove = useMut((id: string) => api.deleteTeam(id), "Team archived");

  const open = () => {
    form.reset({ ...blank, org_id: orgs.data?.[0]?.id ?? "" });
    setCreating(true);
  };
  // With no org yet there is nothing to create a team in; with one it is picked for the
  // caller. Keep Create disabled until the org list answers so the body never carries "".
  const selectedOrgId = form.values.org_id || orgs.data?.[0]?.id || "";
  const orgReady = !!selectedOrgId;
  const submit = async () => {
    if (!form.validate()) return false;
    return form.run(
      () => create.mutateAsync(form.values),
      POLICY_ALIAS,
    );
  };

  return (
    <>
      <PageHeader
        title="Teams"
        hint="Access grants are installation-wide; rate limits and budget apply to the selected zone."
        actions={<CreateButton can={perms.canCreateTeam} onClick={open}>New team</CreateButton>}
      />
      <DataTable
        rows={teams.data}
        loading={teams.isPending}
        error={teams.error}
        onRetry={() => void teams.refetch()}
        rowKey={(row) => row.id}
        empty="No teams yet."
        columns={[
          {
            key: "name",
            header: "Name",
            sort: (a, b) => a.name.localeCompare(b.name),
            cell: (row) => <Link to="/teams/$teamId" params={{ teamId: row.id }}><strong>{row.name}</strong></Link>,
          },
          ...(showOrg ? [{ key: "org", header: "Org", cell: (row: TeamAny) => orgName(row.org_id) }] : []),
          { key: "access", header: "Access", cell: (row) => (hasPolicy(row) ? <AccessSummary p={row} /> : "—") },
          { key: "limits", header: `Limits in ${zoneLabel}`, cell: (row) => (hasPolicy(row) ? <LimitsSummary p={row} /> : "—") },
          {
            key: "actions",
            header: "",
            cell: (row) => (
              <RowActions
                canEdit={perms.teamAdmin(row.id)}
                canDelete={perms.canDeleteTeam(row.id)}
                deleteLabel="Archive"
                deleteReason="Only an org admin or an installation admin can archive a team"
                onEdit={() => void navigate({ to: "/teams/$teamId", params: { teamId: row.id } })}
                onDelete={() => setDeleting(row)}
              />
            ),
          },
        ]}
      />
      <FormDialog
        open={creating}
        title="New team"
        submitLabel="Create"
        submitDisabled={!orgReady}
        onClose={() => setCreating(false)}
        onSubmit={submit}
      >
        <TextField label="Name" value={form.values.name} onChange={(value) => form.set("name", value)} error={form.errors.name} autoFocus />
        {orgs.error ? (
          <Alert variant="destructive" data-testid="orgs-error">
            <AlertDescription className="flex flex-wrap items-center gap-3">
              <span>Could not load orgs: {orgs.error.message}</span>
              <Button type="button" variant="outline" size="sm" disabled={orgs.isFetching} onClick={() => void orgs.refetch()}>
                {orgs.isFetching ? "Retrying…" : "Retry"}
              </Button>
            </AlertDescription>
          </Alert>
        ) : orgs.isPending ? (
          <p className="m-0 text-sm text-muted-foreground" aria-busy="true">
            Loading orgs…
          </p>
        ) : (orgs.data?.length ?? 0) > 1 ? (
          <SelectField
            label="Org"
            value={selectedOrgId}
            onChange={(value) => form.set("org_id", value)}
            options={(orgs.data ?? []).map((org) => ({ value: org.id, label: org.name }))}
          />
        ) : orgs.data?.length === 1 ? (
          <p className="m-0 text-sm text-muted-foreground">Created in {orgs.data[0].name}.</p>
        ) : (
          <p className="m-0 text-sm text-muted-foreground">
            There is no org yet. An installation admin can create one, then a team belongs to it.
          </p>
        )}
        {perms.canCreateTeam && (
          <>
            <PolicyFields
              values={form.values}
              errors={form.errors}
              set={form.set}
              isTeam
              parent={(orgs.data ?? []).find((org) => org.id === selectedOrgId)}
            />
            <div className="border-t pt-3 text-sm font-semibold">Member key limits</div>
            <NumberField
              label="Max keys per member"
              min={1}
              value={form.values.max_keys_per_member}
              onChange={(value) => form.set("max_keys_per_member", value)}
              error={form.errors.max_keys_per_member}
              hint="Blank means no limit; revoking a key frees a slot and the cap is checked only on creation."
            />
            <NumberField
              label="Longest member key lifetime (seconds)"
              min={1}
              value={form.values.max_member_key_lifetime_seconds}
              onChange={(value) => form.set("max_member_key_lifetime_seconds", value)}
              error={form.errors.max_member_key_lifetime_seconds}
              hint="Blank means no limit; member keys must expire within this many seconds."
              note={form.values.max_member_key_lifetime_seconds ? fmtLifetime(form.values.max_member_key_lifetime_seconds) : undefined}
            />
          </>
        )}
      </FormDialog>
      <ConfirmDialog
        open={!!deleting}
        title="Archive team"
        confirmLabel="Archive"
        message={`Archive “${deleting?.name}”? This cannot be undone. Its keys are revoked, its service accounts deactivated, and the name becomes free again.`}
        onConfirm={() => remove.mutateAsync(deleting!.id)}
        onClose={() => setDeleting(null)}
      />
    </>
  );
}
