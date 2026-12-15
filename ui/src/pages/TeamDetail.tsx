import { BanIcon, PauseIcon, PencilIcon, PlayIcon, RefreshCwIcon } from "lucide-react";
import { Link, useNavigate, useParams } from "@tanstack/react-router";
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { api, ApiError, hasPolicy, type ZoneMemberDefaultsOut, type Key, type Member, type Schemas, type ServiceAccount, type Team, type TeamAny } from "../api";
import { Badge, fmtDate, InheritedBadge, KeyBadge, PageHeader, SuspendedReason } from "../components/Bits";
import { ConfirmDialog } from "../components/Confirm";
import { FormDialog, NumberField, required, SelectField, TextField, useForm } from "../components/Form";
import { blankKeyLimits, KeyLimitFields, keyLimitsBody, keyCreationBlock, keyRuleNotes, type KeyLimitCap, type KeyLimitValues } from "../components/KeyLimits";
import { blankKeyModels, KeyModelPicker, KeyModels, keyModelsBody, type KeyModelState } from "../components/PermissionPicker";
import { AccessSummary, blankPolicy, LimitsSummary, limitsChanged, PolicyFields, policyBody, policyFrom, POLICY_ALIAS, saveZoneLimits, zoneLimits, type PolicyValues } from "../components/Policy";
import { CreateButton, IconAction, RowActions } from "../components/RowActions";
import { DataTable } from "../components/Table";
import { Alert, AlertDescription } from "../components/ui/alert";
import { Button } from "../components/ui/button";
import { Card } from "../components/ui/card";
import { ComboboxField } from "../components/ui/combobox-field";
import { DescriptionDetails, DescriptionList, DescriptionTerm } from "../components/ui/description-list";
import { HelpTip } from "../components/ui/help-tip";
import { GuardrailBindings } from "../components/Guardrails";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "../components/ui/tabs";
import { useAction, useCan, useMe, useMut, useOrgLayer, useSecretMut } from "../hooks";
import { useShowSecret } from "../components/SecretProvider";
import { useToast } from "../components/Toast";
import { KeyEditDialog, RotateKeyDialog } from "./KeyDialogs";
import { expiryFromDay, fmtLifetime, lastExpiryDay, rotationNote, rotationRowNote } from "./keyText";
import { ownerLabelOf, TeamUsage } from "./TeamUsage";
import { KeyPill, RuleViolationBadge } from "../components/KeyPill";
import { useZone } from "../zone";

const TABS = [
  { id: "members", label: "Members" },
  { id: "service-accounts", label: "Service accounts" },
  { id: "keys", label: "Keys" },
  { id: "usage", label: "Usage" },
  { id: "settings", label: "Settings" },
] as const;

type Tab = (typeof TABS)[number]["id"];

export function TeamDetail() {
  const { teamId } = useParams({ strict: false }) as { teamId: string };
  const perms = useCan();
  const canListTeams = perms.isInstallationAdmin || perms.isTeamAdmin;
  const [tab, setTab] = useState<Tab | null>(null);
  const [externallyManagedTeamId, setExternallyManagedTeamId] = useState<string | null>(null);
  const team = useQuery({ queryKey: ["team", teamId], queryFn: () => api.team(teamId), enabled: !!teamId });

  if (team.isPending) return <div className="p-8 text-center text-muted-foreground" aria-busy="true">Loading team…</div>;
  if (team.error || !team.data) {
    return (
      <Alert variant="destructive" data-testid="state-error">
        <AlertDescription>{team.error?.message ?? "Team not found."}</AlertDescription>
      </Alert>
    );
  }

  const data = team.data;
  // The server sends the team policy only to a team admin (or higher); members and
  // service-account lists are the same view, so a plain member's tabs never request them.
  const full = hasPolicy(data) ? data : null;
  const tabs = TABS.filter((item) =>
    item.id === "members" || item.id === "service-accounts" ? full !== null : true,
  );
  const selected = tab !== null && tabs.some((item) => item.id === tab) ? tab : tabs[0].id;

  return (
    <>
      <PageHeader
        title={data.name}
        actions={
          <Button variant="outline" asChild>
            {canListTeams ? <Link to="/teams">All teams</Link> : <Link to="/">Home</Link>}
          </Button>
        }
      />
      <Tabs value={selected} onValueChange={(value) => setTab(value as Tab)} activationMode="manual">
        <TabsList aria-label="Team sections" className="mb-4 max-w-full justify-start overflow-x-auto">
          {tabs.map((item) => (
            <TabsTrigger key={item.id} value={item.id} className="flex-none">
              {item.label}
            </TabsTrigger>
          ))}
        </TabsList>
        <TabsContent value="members">
          {full && (
            <MembersPanel
              team={full}
              managedExternally={externallyManagedTeamId === teamId}
              onManagedExternally={() => setExternallyManagedTeamId(teamId)}
            />
          )}
        </TabsContent>
        <TabsContent value="service-accounts">{full && <ServiceAccountsPanel team={full} />}</TabsContent>
        <TabsContent value="keys">
          <KeysPanel team={data} />
        </TabsContent>
        <TabsContent value="usage">
          <TeamUsage team={data} />
        </TabsContent>
        <TabsContent value="settings">
          <TeamSettings team={data} />
        </TabsContent>
      </Tabs>
    </>
  );
}

type MemberValues = PolicyValues & { user_id: string; email: string; role: Schemas["TeamRole"] };
const blankMember: MemberValues = { user_id: "", email: "", role: "member", ...blankPolicy() };

function isManagedConflict(error: unknown) {
  return error instanceof ApiError && error.status === 409 && error.code === "managed_externally";
}

/** createMember lookup failures (404 user_not_found, 409 conflict) rendered on the email field. */
function memberLookupError(error: unknown) {
  if (!(error instanceof ApiError)) return undefined;
  if (error.status === 404 && error.code === "user_not_found") return "No user with this email address exists.";
  if (error.status === 409 && error.code === "conflict") {
    if (/not active/i.test(error.message)) return "This user is inactive and cannot be added.";
    if (/already a member/i.test(error.message)) return "This user is already a member of this team.";
    return error.message;
  }
  return undefined;
}

function MembersPanel({
  team,
  managedExternally,
  onManagedExternally,
}: {
  team: Team;
  managedExternally: boolean;
  onManagedExternally: () => void;
}) {
  const perms = useCan();
  const me = useMe();
  const isAdmin = perms.teamAdmin(team.id, team.org_id);
  const grantManagementDisabled =
    !!me.data && "manages_grants" in me.data && me.data.manages_grants === false;
  const memberWritesDisabled = managedExternally || grantManagementDisabled;
  const list = useQuery({ queryKey: ["members", team.id], queryFn: () => api.members(team.id) });
  const userDirectory = useQuery({
    queryKey: ["user-directory"],
    queryFn: () => api.users(),
    enabled: perms.isInstallationAdmin,
  });
  const [editing, setEditing] = useState<Member | "new" | null>(null);
  const [deleting, setDeleting] = useState<Member | null>(null);
  const form = useForm<MemberValues>(blankMember, { email: required("Email") });
  // An inherited admin may still be added as a direct member, so only memberships count.
  const existingUserIds = new Set((list.data ?? []).filter((member) => member.direct).map((member) => member.user_id));
  const matchingUsers = (userDirectory.data ?? []).filter(
    (user) =>
      user.is_active &&
      !existingUserIds.has(user.id) &&
      user.email.toLowerCase().includes(form.values.email.trim().toLowerCase()),
  );

  // Only an org admin or installation admin may hand out or change a team admin role; a team
  // admin edits limits and leaves the existing role alone.
  const canAssignAdmin = perms.canAssignTeamAdmin(team.id, team.org_id);
  const zoneState = useZone();
  const zone = zoneState.id;
  const zoneLabel = zoneState.zone?.name || zone;
  const save = useMut(async ({ member, values }: { member: Member | null; values: MemberValues }) => {
    try {
      const saved = member
        ? await api.updateMember(team.id, member.user_id, {
            ...(canAssignAdmin ? { role: values.role } : {}),
            ...policyBody(values),
          })
        : await api.createMember(team.id, {
            ...(values.user_id ? { user_id: values.user_id.trim() } : { email: values.email.trim() }),
            role: canAssignAdmin ? values.role : "member",
            ...policyBody(values),
          });
      const before = member ? policyFrom(member, false, zone) : blankMember;
      if (limitsChanged(before, values)) await saveZoneLimits(zone, { team_id: team.id, user_id: saved.user_id }, values);
      return saved;
    } catch (error) {
      if (isManagedConflict(error)) onManagedExternally();
      throw error;
    }
  }, "Member saved");
  const remove = useMut(async (member: Member) => {
    try {
      return await api.deleteMember(team.id, member.user_id);
    } catch (error) {
      if (isManagedConflict(error)) onManagedExternally();
      throw error;
    }
  }, "Member removed");

  const open = (member: Member | "new") => {
    form.reset(
      member === "new"
        ? blankMember
        : { user_id: member.user_id, email: member.email, role: member.role, ...policyFrom(member, false, zone) },
    );
    setEditing(member);
  };
  const submit = async () => {
    if (memberWritesDisabled || !form.validate()) return false;
    try {
      return await form.run(() =>
        save.mutateAsync({
          member: editing === "new" ? null : (editing as Member),
          values: form.values,
        }),
        POLICY_ALIAS,
      );
    } catch (error) {
      // Lookup failures belong to the email field: keep the dialog open and say why inline.
      const message = editing === "new" ? memberLookupError(error) : undefined;
      if (!message) throw error;
      form.setError("email", message);
      return false;
    }
  };

  return (
    <>
      <div className="mb-3 flex flex-wrap items-center justify-between gap-3">
        <h2 className="m-0">Members</h2>
        <CreateButton can={isAdmin && !memberWritesDisabled} onClick={() => open("new")}>Add member</CreateButton>
      </div>
      {memberWritesDisabled && (
        <Alert variant="warn" role="status">
          <AlertDescription>Membership is managed by your identity provider / IAM.</AlertDescription>
        </Alert>
      )}
      <DataTable
        rows={list.data}
        loading={list.isPending}
        error={list.error}
        onRetry={() => void list.refetch()}
        rowKey={(member) => member.user_id}
        empty="No members yet."
        columns={[
          { key: "email", header: "Email", sort: (a, b) => a.email.localeCompare(b.email), cell: (member) => <><strong>{member.email}</strong>{!member.user_active && <> <Badge tone="danger">Inactive</Badge></>}</> },
          { key: "name", header: "Name", cell: (member) => member.display_name || "—" },
          {
            key: "role",
            header: "Role",
            cell: (member) => (
              <span className="inline-flex flex-wrap gap-1">
                <Badge tone="info">{member.role}</Badge>
                <InheritedBadge from={member.inherited_from} />
              </span>
            ),
          },
          { key: "access", header: "Access", cell: (member) => <AccessSummary p={member} /> },
          { key: "limits", header: `Limits in ${zoneLabel}`, cell: (member) => <LimitsSummary p={member} /> },
          {
            key: "actions",
            header: "",
            cell: (member) => (
              // An inherited admin has no membership here; the role changes where it is granted.
              member.direct ? (
                <RowActions
                  canEdit={isAdmin && !memberWritesDisabled}
                  // Removing an admin is org-level; a team admin removes plain members.
                  canDelete={isAdmin && !memberWritesDisabled && (member.role === "member" || canAssignAdmin)}
                  onEdit={() => open(member)}
                  onDelete={() => setDeleting(member)}
                />
              ) : null
            ),
          },
        ]}
      />
      <FormDialog
        open={!!editing}
        title={editing === "new" ? "Add member" : "Edit member"}
        submitLabel={editing === "new" ? "Add member" : "Save"}
        onClose={() => setEditing(null)}
        onSubmit={submit}
        submitDisabled={memberWritesDisabled}
      >
        {memberWritesDisabled && (
          <Alert variant="warn" role="status">
            <AlertDescription>Membership is managed by your identity provider / IAM.</AlertDescription>
          </Alert>
        )}
        <fieldset className="m-0 flex min-w-0 flex-col gap-3.5 border-0 p-0" disabled={memberWritesDisabled}>
          {editing === "new" ? (
            <>
              <TextField
                label="Email"
                value={form.values.email}
                onChange={(value) => {
                  form.set("email", value);
                  form.set("user_id", "");
                }}
                error={form.errors.email}
                hint="The email must belong to an existing user."
                autoFocus
              />
              {perms.isInstallationAdmin && (
                <ComboboxField
                  label="User"
                  value={form.values.user_id}
                  onChange={(value) => {
                    form.set("user_id", value);
                    const user = matchingUsers.find((candidate) => candidate.id === value);
                    if (user) form.set("email", user.email);
                  }}
                  hint="Only active users who are not already a direct member are shown."
                  options={[
                    {
                      value: "",
                      label: userDirectory.isPending
                        ? "Loading users…"
                        : matchingUsers.length
                          ? "Select a user (optional)"
                          : "No matching users",
                    },
                    ...matchingUsers.map((user) => ({
                      value: user.id,
                      label: user.email,
                    })),
                  ]}
                />
              )}
            </>
          ) : editing ? (
            <div className="flex flex-col gap-1">
              <span className="text-sm font-semibold">Email</span>
              <span className="text-sm text-muted-foreground">{(editing as Member).email}</span>
            </div>
          ) : null}
          {canAssignAdmin && (
            <SelectField
              label="Role"
              value={form.values.role}
              onChange={(value) => form.set("role", value as Schemas["TeamRole"])}
              options={[
                { value: "admin", label: "Admin" },
                { value: "member", label: "Member" },
              ]}
            />
          )}
          <div className="flex items-center gap-1 text-sm font-medium">
            Member policy
            <HelpTip label="Member policy" text="This exception overrides member defaults but remains capped by the team's effective limits." />
          </div>
          <PolicyFields values={form.values} errors={form.errors} set={form.set} team={team} />
        </fieldset>
      </FormDialog>
      <ConfirmDialog
        open={!!deleting}
        title="Remove member"
        confirmLabel="Remove"
        message={
          deleting?.inherited_from
            ? `Remove ${deleting.email}'s membership of ${team.name}? They stay an admin by inheritance and keep their keys.`
            : `Remove ${deleting?.email} from ${team.name}? Their active keys will be suspended.`
        }
        onConfirm={() => remove.mutateAsync(deleting!)}
        onClose={() => setDeleting(null)}
      />
    </>
  );
}

type ServiceValues = PolicyValues & { name: string; description: string };
const blankService: ServiceValues = { name: "", description: "", ...blankPolicy() };

function ServiceAccountsPanel({ team }: { team: Team }) {
  const perms = useCan();
  const isAdmin = perms.teamAdmin(team.id, team.org_id);
  const list = useQuery({ queryKey: ["service-accounts", team.id], queryFn: () => api.serviceAccounts(team.id) });
  const [editing, setEditing] = useState<ServiceAccount | "new" | null>(null);
  const [deleting, setDeleting] = useState<ServiceAccount | null>(null);
  const [toggling, setToggling] = useState<ServiceAccount | null>(null);
  const zoneState = useZone();
  const zone = zoneState.id;
  const zoneLabel = zoneState.zone?.name || zone;
  const form = useForm<ServiceValues>(blankService, { name: required("Name") });
  const save = useMut(
    async ({ account, values }: { account: ServiceAccount | null; values: ServiceValues }) => {
      const saved = account
        ? await api.updateServiceAccount(account.id, { name: values.name, description: values.description, ...policyBody(values) })
        : await api.createServiceAccount(team.id, { name: values.name, description: values.description, ...policyBody(values) });
      const before = account ? policyFrom(account, false, zone) : blankService;
      if (limitsChanged(before, values)) await saveZoneLimits(zone, { team_id: team.id, service_account_id: saved.id }, values);
      return saved;
    },
    "Service account saved",
  );
  const remove = useMut((account: ServiceAccount) => api.deleteServiceAccount(account.id), "Service account deleted");
  const setActive = useMut(
    ({ account, active }: { account: ServiceAccount; active: boolean }) =>
      api.updateServiceAccount(account.id, { is_active: active }),
    (account) => (account.is_active ? "Service account reactivated" : "Service account deactivated"),
  );

  const open = (account: ServiceAccount | "new") => {
    form.reset(
      account === "new"
        ? blankService
        : { name: account.name, description: account.description, ...policyFrom(account, false, zone) },
    );
    setEditing(account);
  };
  const submit = async () => {
    if (!form.validate()) return false;
    return form.run(() =>
      save.mutateAsync({
        account: editing === "new" ? null : (editing as ServiceAccount),
        values: form.values,
      }),
      POLICY_ALIAS,
    );
  };

  return (
    <>
      <div className="mb-3 flex flex-wrap items-center justify-between gap-3">
        <h2 className="m-0">Service accounts</h2>
        <CreateButton can={isAdmin} onClick={() => open("new")}>New service account</CreateButton>
      </div>
      <DataTable
        rows={list.data}
        loading={list.isPending}
        error={list.error}
        onRetry={() => void list.refetch()}
        rowKey={(account) => account.id}
        empty="No service accounts yet."
        columns={[
          { key: "name", header: "Name", sort: (a, b) => a.name.localeCompare(b.name), cell: (account) => <strong>{account.name}</strong> },
          { key: "description", header: "Description", cell: (account) => account.description || "—" },
          {
            key: "status",
            header: "Status",
            cell: (account) => (
              <Badge tone={account.is_active ? "ok" : "danger"}>{account.is_active ? "Active" : "Deactivated"}</Badge>
            ),
          },
          { key: "access", header: "Access", cell: (account) => <AccessSummary p={account} /> },
          { key: "limits", header: `Limits in ${zoneLabel}`, cell: (account) => <LimitsSummary p={account} /> },
          {
            key: "actions",
            header: "",
            cell: (account) => (
              <RowActions
                canEdit={isAdmin}
                canDelete={isAdmin}
                onEdit={() => open(account)}
                onDelete={() => setDeleting(account)}
                extra={
                  <Button variant="outline" size="sm" disabled={!isAdmin} onClick={() => setToggling(account)}>
                    {account.is_active ? "Deactivate" : "Reactivate"}
                  </Button>
                }
              />
            ),
          },
        ]}
      />
      <FormDialog
        open={!!editing}
        title={editing === "new" ? "New service account" : "Edit service account"}
        submitLabel={editing === "new" ? "Create" : "Save"}
        onClose={() => setEditing(null)}
        onSubmit={submit}
      >
        <TextField label="Name" value={form.values.name} onChange={(value) => form.set("name", value)} error={form.errors.name} autoFocus />
        <TextField label="Description" value={form.values.description} onChange={(value) => form.set("description", value)} />
        <div className="flex items-center gap-1 text-sm font-medium">
          Account policy
          <HelpTip label="Account policy" text="These limits cap the account's keys, which stop working while the account is deactivated." />
        </div>
        <PolicyFields values={form.values} errors={form.errors} set={form.set} team={team} />
      </FormDialog>
      <ConfirmDialog
        open={!!deleting}
        title="Delete service account"
        message={`Delete “${deleting?.name}”? Accounts with keys cannot be deleted.`}
        onConfirm={() => remove.mutateAsync(deleting!)}
        onClose={() => setDeleting(null)}
      />
      <ConfirmDialog
        open={!!toggling}
        title={toggling?.is_active ? "Deactivate service account" : "Reactivate service account"}
        confirmLabel={toggling?.is_active ? "Deactivate" : "Reactivate"}
        message={
          toggling?.is_active
            ? `Deactivate “${toggling?.name}”? Its keys stop being served immediately. The account and its keys are kept; reactivating makes the non-revoked keys work again.`
            : `Reactivate “${toggling?.name}”? Its non-revoked keys are served by the gateway again.`
        }
        onConfirm={() => setActive.mutateAsync({ account: toggling!, active: !toggling!.is_active })}
        onClose={() => setToggling(null)}
      />
    </>
  );
}

type KeyValues = KeyLimitValues & { name: string; service_account_id: string; expires: string; models: KeyModelState };
const blankKey: KeyValues = { name: "", service_account_id: "", expires: "", models: blankKeyModels(), ...blankKeyLimits() };

/** The smaller of two optional caps (limits, lifetimes or key counts); null means none. */
const minCap = (a: number | null | undefined, b: number | null | undefined) =>
  a == null ? (b ?? null) : b == null ? a : Math.min(a, b);

/** A stored policy or member default, as the two limit fields. */
const policyLimits = (p: { rpm_limit?: number | null; tpm_limit?: number | null }): KeyLimitValues => ({
  rpm_limit: p.rpm_limit ?? null,
  tpm_limit: p.tpm_limit ?? null,
});

const clampLimits = (own: KeyLimitValues, parent: KeyLimitValues): KeyLimitValues => ({
  rpm_limit: minCap(own.rpm_limit, parent.rpm_limit),
  tpm_limit: minCap(own.tpm_limit, parent.tpm_limit),
});

function KeysPanel({ team }: { team: TeamAny }) {
  const me = useMe();
  const perms = useCan();
  const showSecret = useShowSecret();
  const isAdmin = perms.teamAdmin(team.id, team.org_id);
  const zone = useZone();
  const zoneLabel = zone.zone?.name || zone.id;
  const full = hasPolicy(team) ? team : null;
  const teamLimits = full ? policyLimits(zoneLimits(full, zone.id)) : undefined;
  const myTeam = me.data?.teams.find((row) => row.team_id === team.id);
  const myLimits = myTeam?.by_zone?.[zone.id]?.limits ?? myTeam?.limits;
  // The member and service-account lists are the team-admin view; a plain member's own
  // keys need neither (the server forces the list to their own keys).
  const members = useQuery({ queryKey: ["members", team.id], queryFn: () => api.members(team.id), enabled: isAdmin });
  const accounts = useQuery({ queryKey: ["service-accounts", team.id], queryFn: () => api.serviceAccounts(team.id), enabled: isAdmin });
  const keys = useQuery({ queryKey: ["team-keys", team.id, zone.id], queryFn: () => api.teamKeys(team.id, zone.id) });
  const [creating, setCreating] = useState(false);
  const [editingKey, setEditingKey] = useState<Key | null>(null);
  const [rotating, setRotating] = useState<Key | null>(null);
  const [revoking, setRevoking] = useState<Key | null>(null);
  const ownerOptions = [
    ...(perms.canCreateOwnKey(team.id) && !!me.data?.user_id
      ? [{ value: "", label: me.data.email ?? "My account" }]
      : []),
    ...(isAdmin
      ? (accounts.data ?? []).filter((account) => account.is_active).map((account) => ({ value: account.id, label: account.name }))
      : []),
  ];
  const form = useForm<KeyValues>(blankKey, { name: required("Name") });
  const create = useSecretMut(
    (values: KeyValues) => {
      const { models, ...rest } = values;
      return api.createKey(team.id, {
        name: values.name,
        zone: zone.id,
        expires_at: expiryFromDay(values.expires),
        service_account_id: values.service_account_id || null,
        ...keyLimitsBody(rest),
        ...keyModelsBody(models),
      });
    },
    (value) => showSecret({ value, title: "API key created" }),
  );
  const setLifecycle = useAction(
    ({ key, lifecycle }: { key: Key; lifecycle: "active" | "suspended" }) =>
      api.updateKey(key.id, { lifecycle }),
    "Key updated",
  );
  const revoke = useMut((key: Key) => api.revokeKey(key.id), "Key revoked");

  const openNew = () => {
    const defaultOwner = ownerOptions[0]?.value ?? "";
    form.reset({ ...blankKey, service_account_id: defaultOwner });
    setCreating(true);
  };
  // The owner's effective limits, where the API provides them: the caller's own
  // membership has an exact value from /users/me, and a member or service account's
  // stored policy is clamped by the team's policy (the org may lower it further).
  const userCap = (userId: string | null): KeyLimitCap => {
    if (!userId) return undefined;
    if (userId === me.data?.user_id && myLimits) return myLimits;
    if (!full || !teamLimits) return undefined;
    const member = members.data?.find((row) => row.user_id === userId);
    const defaults: KeyLimitValues = {
      rpm_limit: full.member_defaults_by_zone?.[zone.id]?.rpm_limit ?? null,
      tpm_limit: full.member_defaults_by_zone?.[zone.id]?.tpm_limit ?? null,
    };
    const mine = zoneLimits(member, zone.id);
    const own = member ? {
      rpm_limit: mine.rpm_limit ?? defaults.rpm_limit,
      tpm_limit: mine.tpm_limit ?? defaults.tpm_limit,
    } : defaults;
    return clampLimits(own, teamLimits);
  };
  const accountCap = (accountId: string | null): KeyLimitCap => {
    const account = accounts.data?.find((row) => row.id === accountId);
    if (!account) return undefined;
    const own = policyLimits(zoneLimits(account, zone.id));
    return teamLimits ? clampLimits(own, teamLimits) : own;
  };
  const capFor = (key: Key | "new"): KeyLimitCap => {
    if (key === "new") return form.values.service_account_id ? accountCap(form.values.service_account_id) : userCap(me.data?.user_id ?? null);
    return key.owner_kind === "service_account" ? accountCap(key.service_account_id) : userCap(key.user_id);
  };
  const exactCap = (key: Key | "new") =>
    key === "new" ? !form.values.service_account_id : key.owner_kind === "user" && key.user_id === me.data?.user_id;
  const memberKey = !form.values.service_account_id;
  const zoneLifetime = zone.zone?.key_max_lifetime_seconds ?? null;
  const teamLifetime = memberKey ? (team.max_member_key_lifetime_seconds ?? null) : null;
  const lifetime = minCap(zoneLifetime, teamLifetime);
  const effectiveMemberCap = minCap(zone.zone?.key_max_per_member, team.max_keys_per_member);
  const myKeyCount =
    myTeam?.by_zone?.[zone.id]?.key_count ??
    (me.data?.user_id && keys.data
      ? keys.data.filter((k) => k.owner_kind === "user" && k.user_id === me.data?.user_id && k.lifecycle !== "revoked").length
      : undefined);
  const blocked = keyCreationBlock(zone.zone, zoneLabel, {
    role: isAdmin ? "admin" : "member",
    inherited: perms.isInstallationAdmin ? "installation" : myTeam?.inherited_from,
    serviceAccount: !memberKey,
    keyCount: myKeyCount,
    perMemberCap: effectiveMemberCap,
  });
  const ruleNotes = keyRuleNotes(zone.zone, zoneLabel, memberKey ? effectiveMemberCap : null, lifetime);
  const expiryMax = lifetime === null ? undefined : lastExpiryDay(lifetime);
  const expiryHint =
    lifetime === null
      ? zone.zone?.key_expiry_required
        ? `Required in ${zoneLabel}.`
        : "Empty means the key never expires."
      : `Optional. Keys here live at most ${fmtLifetime(lifetime)}; empty uses that limit. The latest day is ${expiryMax}.`;
  const submit = async () => {
    if (!form.validate()) return false;
    return form.run(() => create.mutateAsync(form.values), { expires_at: "expires", model_access: "models", allowed_models: "models", allowed_groups: "models" });
  };
  const accountDeactivated = (key: Key) =>
    key.owner_kind === "service_account" &&
    accounts.data?.find((account) => account.id === key.service_account_id)?.is_active === false;
  // The models the new key's owner may call, which bound what the key can be narrowed to (null = every name).
  const ownerScope = (accountId: string): string[] | null => {
    if (!accountId) return myTeam ? (myTeam.all_models ? null : myTeam.models) : null;
    const account = accounts.data?.find((row) => row.id === accountId);
    const parent = full?.effective_models ?? null;
    if (!account || account.model_access !== "list") return parent;
    return parent ? account.granted_models.filter((name) => parent.includes(name)) : account.granted_models;
  };
  const ownerName = (key: Key) =>
    ownerLabelOf(key.owner_kind, key.owner_kind === "service_account" ? key.service_account_id : key.user_id, {
      members: members.data,
      accounts: accounts.data,
      me: me.data,
    });
  const canResume = (key: Key) => {
    if (!perms.canResumeKey(key)) return false;
    if (key.user_id === me.data?.user_id) return true;
    if (
      key.owner_kind === "user" &&
      (key.suspended_reason === "owner_removed" || key.suspended_reason === "owner_deactivated")
    ) {
      return members.data?.some((member) => member.user_id === key.user_id) ?? false;
    }
    return true;
  };
  // What the Resume button allows on this row, so rotation guidance never points at a disabled button.
  const canResumeHere = (key: Key) =>
    canResume(key) && !accountDeactivated(key) && !(key.owner_kind === "user" && key.owner_active === false);

  const editLifetime = editingKey
    ? editingKey.owner_kind === "user"
      ? minCap(team.max_member_key_lifetime_seconds, zoneLifetime)
      : zoneLifetime
    : null;

  return (
    <>
      <div className="mb-3 flex flex-wrap items-center justify-between gap-3">
        <h2 className="m-0">Keys</h2>
        <CreateButton can={ownerOptions.length > 0} onClick={openNew}>New key</CreateButton>
      </div>
      <DataTable
        rows={keys.data}
        loading={keys.isPending || (isAdmin && (members.isPending || accounts.isPending))}
        error={keys.error ?? (isAdmin ? (members.error ?? accounts.error) : null)}
        onRetry={() => {
          void keys.refetch();
          if (isAdmin) {
            void members.refetch();
            void accounts.refetch();
          }
        }}
        rowKey={(key) => key.id}
        empty={`No keys in this team in ${zoneLabel}.`}
        columns={[
          { key: "name", header: "Name", sort: (a, b) => a.name.localeCompare(b.name), cell: (key) => (
            <>
              <KeyPill keyRef={key} owner={key.owner_kind === "service_account" ? undefined : ownerName(key)} />
              <code className="block text-xs text-muted-foreground sm:hidden">{key.display_prefix}…</code>
            </>
          ) },
          { key: "owner", header: "Owner", cell: (key) => <>{key.owner_kind === "service_account" ? "Service account: " : ""}{ownerName(key)}</> },
          {
            key: "status",
            header: "Status",
            cell: (key) => {
              const note = rotationRowNote(key, canResumeHere(key), accountDeactivated(key));
              const saDeactivated = accountDeactivated(key);
              return (
                <span className="flex flex-col gap-0.5 [overflow-wrap:anywhere]">
                  <span>
                    {saDeactivated && key.lifecycle === "active" ? <Badge tone="muted">Deactivated</Badge> : <KeyBadge k={key} />}
                    <SuspendedReason reason={key.suspended_reason} />
                    <RuleViolationBadge keyRef={key} />
                  </span>
                  {saDeactivated && (
                    <span className="text-xs text-muted-foreground" data-testid="sa-deactivated">
                      Service account deactivated
                    </span>
                  )}
                  {note && (
                    <span className="text-xs text-muted-foreground" data-testid={note.startsWith("Old secret") ? "grace" : "rotation-note"}>
                      {note}
                    </span>
                  )}
                </span>
              );
            },
          },
          { key: "models", header: "Models", hideBelow: "sm", cell: (key) => <KeyModels keyRef={key} /> },
          { key: "expires", header: "Expires", cell: (key) => fmtDate(key.expires_at) },
          { key: "created", header: "Created", cell: (key) => fmtDate(key.created_at) },
          {
            key: "actions",
            header: "",
            cell: (key) => {
              if (key.lifecycle === "revoked") return <span className="text-muted-foreground">—</span>;
              const allowed = perms.canManageKey(key);
              const ownerInactive = key.owner_kind === "user" && key.owner_active === false;
              const saDeactivated = accountDeactivated(key);
              const suspended = key.lifecycle === "suspended";
              const resumeReason = ownerInactive
                ? "Cannot resume because the owner is inactive"
                : saDeactivated
                  ? "Cannot resume because the service account is deactivated"
                  : undefined;
              return (
                <div className="flex justify-end gap-0.5 whitespace-nowrap">
                  <IconAction label="Edit" icon={PencilIcon} disabled={!allowed} onClick={() => setEditingKey(key)} />
                  <IconAction label="Rotate" icon={RefreshCwIcon} disabled={!allowed} onClick={() => setRotating(key)} />
                  <IconAction
                    label={suspended ? "Resume" : "Suspend"}
                    icon={suspended ? PlayIcon : PauseIcon}
                    disabled={suspended ? ownerInactive || saDeactivated || !canResume(key) : !allowed}
                    reason={suspended ? resumeReason : undefined}
                    onClick={() => void setLifecycle({ key, lifecycle: suspended ? "active" : "suspended" })}
                  />
                  <IconAction
                    label="Revoke"
                    icon={BanIcon}
                    className="text-destructive hover:bg-destructive/10 hover:text-destructive"
                    disabled={!allowed}
                    onClick={() => setRevoking(key)}
                  />
                </div>
              );
            },
          },
        ]}
      />
      <FormDialog open={creating} title={`New key in ${team.name} (${zoneLabel})`} submitLabel="Create key" submitDisabled={!!blocked} onClose={() => setCreating(false)} onSubmit={submit}>
        {blocked && (
          <Alert variant="destructive" data-testid="key-blocked">
            <AlertDescription>{blocked}</AlertDescription>
          </Alert>
        )}
        {ruleNotes.length > 0 && (
          <ul className="m-0 list-none p-0 text-xs text-muted-foreground" data-testid="zone-key-rules">
            {ruleNotes.map((note) => (
              <li key={note}>{note}</li>
            ))}
          </ul>
        )}
        {ownerOptions.length > 1 && (
          <ComboboxField
            label="Owner"
            value={form.values.service_account_id}
            onChange={(value) => form.set("service_account_id", value)}
            options={ownerOptions}
          />
        )}
        <TextField label="Name" value={form.values.name} onChange={(value) => form.set("name", value)} error={form.errors.name} autoFocus />
        <TextField label="Expires" type="date" value={form.values.expires} max={expiryMax} onChange={(value) => form.set("expires", value)} error={form.errors.expires} note={expiryHint} />
        <KeyLimitFields
          values={form.values}
          errors={form.errors}
          set={form.set}
          cap={capFor("new")}
          capNote={exactCap("new") ? undefined : "the owner's limits, clamped by the team; the org may lower them further"}
        />
        <KeyModelPicker
          access={form.values.models.access}
          onAccess={(access) => form.set("models", { ...form.values.models, access })}
          grant={form.values.models.grant}
          onGrant={(grant) => form.set("models", { ...form.values.models, grant })}
          scope={ownerScope(form.values.service_account_id)}
          error={form.errors.models}
        />
      </FormDialog>
      {editingKey && (
        <KeyEditDialog
          key={editingKey.id}
          target={editingKey}
          lifetime={editLifetime}
          requiredExpiry={editLifetime !== null || !!zone.zone?.key_expiry_required}
          cap={capFor(editingKey)}
          capNote={exactCap(editingKey) ? undefined : "the owner's limits, clamped by the team; the org may lower them further"}
          onClose={() => setEditingKey(null)}
        />
      )}
      <RotateKeyDialog
        target={rotating}
        onClose={() => setRotating(null)}
        canResume={canResumeHere}
        accountDeactivated={accountDeactivated}
        onRotated={(value, key) => {
          setRotating(null);
          showSecret({ value, title: "API key rotated", note: rotationNote(key, canResumeHere(key), accountDeactivated(key)) });
        }}
      />
      <ConfirmDialog
        open={!!revoking}
        title="Revoke key"
        confirmLabel="Revoke"
        message={`Revoke “${revoking?.name}” (${revoking?.display_prefix}…)? Requests using it stop working immediately. This cannot be undone.`}
        onConfirm={() => revoke.mutateAsync(revoking!)}
        onClose={() => setRevoking(null)}
      />
    </>
  );
}

type TeamSettingsValues = PolicyValues & {
  name: string;
  max_keys_per_member: number | null;
  max_member_key_lifetime_seconds: number | null;
  member_rpm_default: number | null;
  member_tpm_default: number | null;
};

const teamSettingsFrom = (team: TeamAny, withPolicy: boolean, zone: string): TeamSettingsValues => {
  const full = hasPolicy(team) ? team : null;
  const defaults: ZoneMemberDefaultsOut = full?.member_defaults_by_zone?.[zone] ?? {};
  return {
    name: team.name,
    ...(withPolicy && full ? policyFrom(full, true, zone) : blankPolicy(true)),
    max_keys_per_member: team.max_keys_per_member ?? null,
    max_member_key_lifetime_seconds: team.max_member_key_lifetime_seconds ?? null,
    member_rpm_default: defaults.rpm_limit ?? null,
    member_tpm_default: defaults.tpm_limit ?? null,
  };
};

const memberDefaultsText = (team: Team, zone: string) => {
  const defaults = team.member_defaults_by_zone?.[zone] ?? {};
  const parts = [
    defaults.rpm_limit != null ? `${defaults.rpm_limit.toLocaleString()} requests/min` : null,
    defaults.tpm_limit != null ? `${defaults.tpm_limit.toLocaleString()} tokens/min` : null,
  ].filter(Boolean);
  return parts.length ? parts.join(" · ") : "No default limits";
};

function TeamSettings({ team }: { team: TeamAny }) {
  const perms = useCan();
  const toast = useToast();
  const navigate = useNavigate();
  const { orgs, show } = useOrgLayer();
  const canEdit = perms.canUpdateTeamSettings(team.id, team.org_id);
  const canSetQuota = perms.canSetTeamQuota(team.id, team.org_id);
  const canDelete = perms.canDeleteTeam(team.id, team.org_id);
  const [editing, setEditing] = useState(false);
  const [archiving, setArchiving] = useState(false);
  const orgName = orgs.data?.find((org) => org.id === team.org_id)?.name;
  const zoneState = useZone();
  const zone = zoneState.id;
  const zoneLabel = zoneState.zone?.name || zone;
  const form = useForm<TeamSettingsValues>(teamSettingsFrom(team, canSetQuota, zone), {
    name: required("Name"),
  });
  const update = useMut(
    async (values: TeamSettingsValues) => {
      const body: Schemas["TeamUpdate"] = {
        name: values.name,
        max_keys_per_member: values.max_keys_per_member,
        max_member_key_lifetime_seconds: values.max_member_key_lifetime_seconds,
      };
      // A team admin edits the name, the member key limits and the member defaults; the
      // team quota (models, rate limits, budget) is sent only by an org admin, so a stale
      // read can never look like a quota change.
      if (canSetQuota) Object.assign(body, policyBody(values));
      const saved = await api.updateTeam(team.id, body);
      // Limits, the budget and the member defaults are the header zone's own rows.
      const before = teamSettingsFrom(team, canSetQuota, zone);
      if (canSetQuota && limitsChanged(before, values)) await saveZoneLimits(zone, { team_id: team.id }, values);
      if (
        before.member_rpm_default !== values.member_rpm_default ||
        before.member_tpm_default !== values.member_tpm_default
      ) {
        try {
          await api.putZoneMemberDefaults(zone, {
            team_id: team.id,
            rpm_limit: values.member_rpm_default,
            tpm_limit: values.member_tpm_default,
          });
        } catch (err) {
          if (err instanceof ApiError && (err.field === "rpm_limit" || err.field === "tpm_limit")) {
            const field = err.field === "rpm_limit" ? "member_rpm_default" : "member_tpm_default";
            throw new ApiError(err.status, err.message, err.code, field, err.retryAfter);
          }
          throw err;
        }
      }
      return saved;
    },
    "Team settings saved",
  );
  const archive = useMut((id: string) => api.deleteTeam(id), () => {
    toast("success", "Team archived");
    void navigate({ to: "/teams" });
  });

  const edit = () => {
    form.reset(teamSettingsFrom(team, canSetQuota, zone));
    setEditing(true);
  };
  const submit = async () => {
    if (!form.validate()) return false;
    return form.run(() => update.mutateAsync(form.values), POLICY_ALIAS);
  };

  return (
    <>
      <div className="mb-3 flex flex-wrap items-center justify-between gap-3">
        <h2 className="m-0 flex items-center gap-1">
          Settings
          {!canEdit && <HelpTip label="Settings" text="Only a team, org or installation admin can change team settings." />}
          {canEdit && !canSetQuota && (
            <HelpTip label="Settings" text="Model access, team rate limits and budget are set by an org or installation admin." />
          )}
        </h2>
        <div className="flex flex-wrap gap-2">
          {canEdit && <Button variant="outline" onClick={edit}>Edit team</Button>}
          {canDelete && (
            <Button
              variant="outline"
              className="text-destructive hover:bg-destructive/10 hover:text-destructive"
              onClick={() => setArchiving(true)}
            >
              Archive team
            </Button>
          )}
        </div>
      </div>
      <Card className="mb-4 gap-3 p-4 shadow-none">
        <DescriptionList>
          <DescriptionTerm>Name</DescriptionTerm>
          <DescriptionDetails>{team.name}</DescriptionDetails>
          {show && orgName && (
            <>
              <DescriptionTerm>Org</DescriptionTerm>
              <DescriptionDetails>
                <Link to="/orgs/$orgId" params={{ orgId: team.org_id }}>{orgName}</Link>
              </DescriptionDetails>
            </>
          )}
          {hasPolicy(team) && (
            <>
              <DescriptionTerm>Access</DescriptionTerm>
              <DescriptionDetails><AccessSummary p={team} /></DescriptionDetails>
              <DescriptionTerm>Limits in {zoneLabel}</DescriptionTerm>
              <DescriptionDetails><LimitsSummary p={team} /></DescriptionDetails>
            </>
          )}
          {hasPolicy(team) && (
            <>
              <DescriptionTerm>Member default limits in {zoneLabel}</DescriptionTerm>
              <DescriptionDetails>{memberDefaultsText(team, zone)}</DescriptionDetails>
            </>
          )}
          <DescriptionTerm>Keys per member</DescriptionTerm>
          <DescriptionDetails>{team.max_keys_per_member ?? "No limit"}</DescriptionDetails>
          <DescriptionTerm>Longest member key lifetime</DescriptionTerm>
          <DescriptionDetails>{fmtLifetime(team.max_member_key_lifetime_seconds)}</DescriptionDetails>
          <DescriptionTerm>Created</DescriptionTerm>
          <DescriptionDetails>{fmtDate(team.created_at)}</DescriptionDetails>
        </DescriptionList>
      </Card>
      <Card className="mb-4 gap-3 p-4 shadow-none" data-testid="team-guardrails">
        <GuardrailBindings
          zone={zone}
          scope={{ team_id: team.id }}
          canEdit={canSetQuota}
          label={`Guardrails in ${zoneLabel}`}
        />
      </Card>
      <FormDialog open={editing} title="Edit team settings" onClose={() => setEditing(false)} onSubmit={submit}>
        <TextField label="Name" value={form.values.name} onChange={(value) => form.set("name", value)} error={form.errors.name} autoFocus />
        {canSetQuota && (
          <PolicyFields values={form.values} errors={form.errors} set={form.set} isTeam parent={orgs.data?.find((org) => org.id === team.org_id)} />
        )}
        <div className="flex items-center gap-1 border-t pt-3 text-sm font-semibold" data-testid="member-defaults-heading">
          Member defaults in {zoneLabel}
          <HelpTip text="Defaults apply to this zone only; switch zones in the header to set another." label="Member defaults" />
        </div>
        <NumberField
          label="Member default requests per minute"
          min={1}
          value={form.values.member_rpm_default}
          onChange={(value) => form.set("member_rpm_default", value)}
          error={form.errors.member_rpm_default}
          hint="Blank removes the default; member exceptions override it and it cannot exceed the team's limit."
        />
        <NumberField
          label="Member default tokens per minute"
          min={1}
          value={form.values.member_tpm_default}
          onChange={(value) => form.set("member_tpm_default", value)}
          error={form.errors.member_tpm_default}
          hint="Blank removes the default; member exceptions override it and it cannot exceed the team's limit."
        />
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
          hint="Blank means no limit; service-account keys are not affected."
          note={form.values.max_member_key_lifetime_seconds ? fmtLifetime(form.values.max_member_key_lifetime_seconds) : undefined}
        />
      </FormDialog>
      <ConfirmDialog
        open={archiving}
        title="Archive team"
        confirmLabel="Archive"
        message={`Archive “${team.name}”? This cannot be undone. Its keys are revoked, its service accounts deactivated, and the name becomes free again.`}
        onConfirm={() => archive.mutateAsync(team.id)}
        onClose={() => setArchiving(false)}
      />
    </>
  );
}
