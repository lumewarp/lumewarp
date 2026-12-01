import { useQuery } from "@tanstack/react-query";
import { useId, useState } from "react";

import { api, ApiError, type Guardrail, type GuardrailScope, type Schemas } from "../api";
import { useGuardrails, useMut } from "../hooks";
import { Section } from "./EditPage";
import { Badge as ShadcnBadge } from "./ui/badge";
import { Checkbox } from "./ui/checkbox";
import { HelpTip } from "./ui/help-tip";
import { Label } from "./ui/label";
import { Skeleton } from "./ui/skeleton";

/** The most guardrails one request runs; the API refuses a binding past it with 409 `guardrail_limit`. */
export const MAX_GUARDRAILS = 4;

export function GuardrailModeBadge({ mode }: { mode: Schemas["GuardrailMode"] }) {
  return <ShadcnBadge variant={mode === "enforce" ? "info" : "muted"}>{mode === "enforce" ? "Enforce" : "Monitor"}</ShadcnBadge>;
}

const ACTION_LABEL: Record<string, string> = {
  denied: "Denied",
  rewritten: "Rewritten",
  monitor_denied: "Would deny",
  error_open: "Failed open",
  error_closed: "Failed closed",
};
/** The badge tone of each guardrail action. */
export const ACTION_TONE: Record<string, "danger" | "info" | "warn" | "muted"> = {
  denied: "danger",
  rewritten: "info",
  monitor_denied: "warn",
  error_open: "warn",
  error_closed: "danger",
};

/** What a guardrail did to a request: the action label, with the raw value for one the UI does not know. */
export const guardrailActionLabel = (action: string) => ACTION_LABEL[action] ?? action;

export function GuardrailActionBadge({ action }: { action: string }) {
  return <ShadcnBadge variant={ACTION_TONE[action] ?? "muted"}>{guardrailActionLabel(action)}</ShadcnBadge>;
}

/** The actions the Requests filter offers, in the API's spelling. */
export const GUARDRAIL_ACTIONS = Object.keys(ACTION_LABEL);

const BINDING_HINT = "Org, team and key guardrails run in that order, then the called name's own; one request runs at most four.";

const scopeKey = (scope: GuardrailScope) => Object.entries(scope)[0] as [keyof GuardrailScope, string];

/** The guardrails bound directly to one scope in one zone, in the order they run. */
export function useScopeGuardrails(zone: string, scope: GuardrailScope, enabled = true) {
  const [field, id] = scopeKey(scope);
  return useQuery({ queryKey: ["guardrail-bindings", zone, field, id], queryFn: () => api.guardrailsForScope(zone, scope), enabled });
}

/**
 * The guardrails bound to one org, team, key or catalog name in one zone, as a checkbox list that writes each
 * change at once (`POST`/`DELETE .../attachments`), independent of the surrounding form's Save.
 *
 * `canEdit` is whether the caller may bind and unbind at this scope; the scope listing carries each binding's id,
 * so whoever may bind may also remove. Without `canEdit` the bound guardrails are listed read-only. A 409 (`guardrail_limit`, or already bound) is shown under the list.
 */
export function GuardrailBindings({
  zone,
  scope,
  canEdit,
  label = "Guardrails",
  heading: showHeading = true,
}: {
  zone: string;
  scope: GuardrailScope;
  canEdit: boolean;
  label?: string;
  /** False inside a Section, whose title and hint already say it. */
  heading?: boolean;
}) {
  const all = useGuardrails(canEdit);
  const bound = useScopeGuardrails(zone, scope);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const idPrefix = useId();
  const attach = useMut((g: Guardrail) => api.attachGuardrail(g.id, zone, scope), "Guardrail attached");
  const detach = useMut(async (g: Guardrail) => {
    const attachmentId = bound.data?.find((b) => b.id === g.id)?.attachment_id;
    if (!attachmentId) throw new Error(`“${g.name}” is no longer attached here.`);
    await api.detachGuardrail(g.id, attachmentId);
  }, "Guardrail detached");

  const boundIds = new Set((bound.data ?? []).map((g) => g.id));
  const full = boundIds.size >= MAX_GUARDRAILS;

  const toggle = async (g: Guardrail, on: boolean) => {
    setError(null);
    setBusy(g.id);
    try {
      await (on ? attach : detach).mutateAsync(g);
    } catch (err) {
      setError(err instanceof ApiError || err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(null);
    }
  };

  const heading = showHeading && (
    <div className="flex items-center gap-1">
      <span className="font-semibold text-sm">{label}</span>
      <HelpTip text={BINDING_HINT} label={label} />
    </div>
  );

  if (bound.isPending || (canEdit && all.isPending)) {
    return (
      <div className="flex flex-col gap-2" data-testid="guardrail-bindings">
        {heading}
        <Skeleton className="h-4 w-full" />
      </div>
    );
  }
  const loadError = bound.error ?? (canEdit ? all.error : null);
  if (loadError) {
    return (
      <div className="flex flex-col gap-2" data-testid="guardrail-bindings">
        {heading}
        <p className="text-[13px] text-destructive" role="alert">
          {loadError.message}
        </p>
      </div>
    );
  }

  if (!canEdit) {
    const rows = bound.data ?? [];
    return (
      <div className="flex flex-col gap-2" data-testid="guardrail-bindings">
        {heading}
        {rows.length ? (
          <div className="flex flex-wrap gap-1.5">
            {rows.map((g) => (
              <ShadcnBadge key={g.id} variant="muted">
                {g.name}
              </ShadcnBadge>
            ))}
          </div>
        ) : (
          <p className="text-sm text-muted-foreground">None</p>
        )}
      </div>
    );
  }

  const choices = all.data ?? [];
  return (
    <div className="flex min-w-0 flex-col gap-2" role="group" aria-label={label} data-testid="guardrail-bindings">
      <div className={`flex flex-wrap items-center gap-2 ${showHeading ? "justify-between" : "justify-end"}`}>
        {heading}
        <span className="text-xs text-muted-foreground" aria-live="polite">
          {boundIds.size} of {MAX_GUARDRAILS}
        </span>
      </div>
      {choices.length === 0 && <p className="text-sm text-muted-foreground">No guardrails exist yet.</p>}
      <div className="grid gap-1.5 sm:grid-cols-2">
        {choices.map((g) => {
          const checked = boundIds.has(g.id);
          const disabled = busy !== null || (!checked && full);
          const domId = `${idPrefix}-${g.id}`;
          return (
            <div key={g.id} className="flex min-w-0 items-center gap-2" data-testid={`guardrail-choice-${g.name}`}>
              <Checkbox id={domId} checked={checked} disabled={disabled} onCheckedChange={(c) => void toggle(g, c === true)} />
              <Label htmlFor={domId} className="min-w-0 flex-1 cursor-pointer font-normal">
                <span className="truncate [overflow-wrap:anywhere]">{g.name}</span>
              </Label>
              <GuardrailModeBadge mode={g.mode} />
            </div>
          );
        })}
      </div>
      {error && (
        <p className="text-[13px] text-destructive" role="alert" data-testid="guardrail-bindings-error">
          {error}
        </p>
      )}
    </div>
  );
}

/** The Guardrails section of a model, alias or router edit page: the name's own bindings in the header zone. */
export function GuardrailSection({ zone, zoneLabel, nameId }: { zone: string; zoneLabel: string; nameId: string }) {
  return (
    <Section title={`Guardrails in ${zoneLabel}`} hint={BINDING_HINT}>
      <GuardrailBindings zone={zone} scope={{ name_id: nameId }} canEdit label="Guardrails" heading={false} />
    </Section>
  );
}
