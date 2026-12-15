import { useState, type ReactNode } from "react";

import type { Key, Schemas } from "../api";
import { TYPE_ICON, typeLabel } from "../lib/modelType";
import { NAME_ICON, type NameKind } from "../lib/nameKind";
import { Badge as ShadcnBadge } from "./ui/badge";
import { Button } from "./ui/button";
import { HelpTip } from "./ui/help-tip";
import { Tooltip, TooltipContent, TooltipTrigger } from "./ui/tooltip";

type Tone = "ok" | "warn" | "danger" | "muted" | "info";

export function KeyBadge({ k }: { k: Key }) {
  if (k.lifecycle === "revoked") return <ShadcnBadge variant="muted">Revoked</ShadcnBadge>;
  if (k.lifecycle === "suspended") return <ShadcnBadge variant="warn">Suspended</ShadcnBadge>;
  if (k.expires_at && new Date(k.expires_at) < new Date()) return <ShadcnBadge variant="danger">Expired</ShadcnBadge>;
  return <ShadcnBadge variant="ok">Active</ShadcnBadge>;
}

export function Badge({ children, tone = "muted" }: { children: ReactNode; tone?: Tone }) {
  return <ShadcnBadge variant={tone}>{children}</ShadcnBadge>;
}

/** Shown when connected gateways report this entity's credential as missing; nothing otherwise. */
export function CredentialMissingBadge({ gateways }: { gateways: string[] | undefined }) {
  if (!gateways || gateways.length === 0) return null;
  const text = `${gateways.length} gateway${gateways.length === 1 ? "" : "s"} cannot find its credential: ${gateways.join(", ")}.`;
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span tabIndex={0} aria-label={`Credential missing. ${text}`} data-testid="credential-missing" className="inline-flex rounded-md focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none">
          <ShadcnBadge variant="warn">Credential missing</ShadcnBadge>
        </span>
      </TooltipTrigger>
      <TooltipContent>{text}</TooltipContent>
    </Tooltip>
  );
}

const BETA_TEXT = "Behaviour and API may change; no rate limits or budgets of its own yet.";

/** Marks a gateway feature still in beta; the caveat shows on hover and focus. */
export function BetaBadge() {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span tabIndex={0} aria-label={`Beta. ${BETA_TEXT}`} data-testid="beta-badge" className="inline-flex rounded-md focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none">
          <ShadcnBadge variant="info">Beta</ShadcnBadge>
        </span>
      </TooltipTrigger>
      <TooltipContent>{BETA_TEXT}</TooltipContent>
    </Tooltip>
  );
}

/** A model's type; nothing for an entry without one (an empty router). */
export function TypeBadge({ type }: { type: Schemas["ModelType"] | null | undefined }) {
  if (!type) return <span className="text-muted-foreground">—</span>;
  const Icon = TYPE_ICON[type];
  return (
    <ShadcnBadge variant="muted">
      <Icon aria-hidden="true" />
      {typeLabel(type)}
    </ShadcnBadge>
  );
}

/** A catalog, MCP or agent name with the icon of its kind; `code` sets the name in monospace. */
export function NameLabel({ kind, name, code = false, className }: { kind: NameKind; name: string; code?: boolean; className?: string }) {
  const Icon = NAME_ICON[kind];
  return (
    <span className={`inline-flex min-w-0 items-center gap-1.5${className ? ` ${className}` : ""}`}>
      <Icon aria-hidden="true" className="size-3.5 shrink-0 text-muted-foreground" />
      {code ? <code className="min-w-0 truncate">{name}</code> : <span className="min-w-0 truncate">{name}</span>}
    </span>
  );
}

/** A model name with its type's icon; the type label is read out and shown on hover. */
export function ModelPill({ name, type }: { name: string; type: Schemas["ModelType"] | null | undefined }) {
  const Icon = type ? TYPE_ICON[type] : null;
  return (
    <ShadcnBadge variant="muted" title={type ? typeLabel(type) : undefined} className="max-w-full">
      {Icon && <Icon aria-hidden="true" />}
      <span className="truncate">{name}</span>
      {type && <span className="sr-only"> ({typeLabel(type)})</span>}
    </ShadcnBadge>
  );
}

const INHERITED_TEXT: Record<Schemas["InheritedFrom"], string> = {
  installation: "Inherited from installation admin",
  org: "Inherited from org admin",
};

/** Marks an admin listed by inheritance: from the installation role or from the team's org. */
export function InheritedBadge({ from }: { from: Schemas["InheritedFrom"] | null | undefined }) {
  if (!from) return null;
  const text = INHERITED_TEXT[from];
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span tabIndex={0} aria-label={text} className="inline-flex rounded-md focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none">
          <ShadcnBadge variant="muted">inherit</ShadcnBadge>
        </span>
      </TooltipTrigger>
      <TooltipContent>{text}</TooltipContent>
    </Tooltip>
  );
}

const SUSPENDED_REASONS: Record<string, string> = {
  owner_removed: "owner removed from team",
  owner_deactivated: "owner deactivated",
  admin: "suspended by admin",
  owner: "suspended by owner",
};

/** Human-readable `suspended_reason` shown next to a key's lifecycle badge. */
export function SuspendedReason({ reason }: { reason: string | null }) {
  if (!reason) return null;
  return <span className="text-muted-foreground"> {SUSPENDED_REASONS[reason] ?? reason.replaceAll("_", " ")}</span>;
}

/** Money is stored as integer nano-USD (1 USD = 1e9). */
export const NANO = 1_000_000_000;
export const nanoToUsd = (n: number | null | undefined) => (n === null || n === undefined ? null : n / NANO);
export const usdToNano = (u: number | null) => (u === null ? null : Math.round(u * NANO));
/** Money, in the reader's currency format. */
export const fmtUsd = (nano: number | null | undefined, empty = "—") =>
  nano === null || nano === undefined ? empty : (nano / NANO).toLocaleString(undefined, { style: "currency", currency: "USD", minimumFractionDigits: 2, maximumFractionDigits: 6 });
/** A summary's money: cents from a dollar up, else four decimals; an amount that would round to zero keeps full precision. */
export const fmtUsdShort = (nano: number) => {
  const usd = nano / NANO;
  if (usd > 0 && usd < 0.0001) return fmtUsd(nano);
  return usd.toLocaleString(undefined, { style: "currency", currency: "USD", minimumFractionDigits: 2, maximumFractionDigits: usd >= 1 ? 2 : 4 });
};
/** Counts and token totals, in the reader's locale. The table and the charts share it. */
export const fmtNumber = (value: number) => value.toLocaleString();

const COMPACT: [number, string][] = [
  [1e12, "T"],
  [1e9, "B"],
  [1e6, "M"],
  [1e3, "k"],
];

/**
 * A large count shortened for charts and summary tiles: 12,345 → 12.3k, 4,567,890,123 → 4.57B, up to T.
 * Three significant digits; below 10,000 the full number. Tables keep `fmtNumber`.
 */
export function fmtCompact(value: number): string {
  const abs = Math.abs(value);
  if (abs < 1e4) return fmtNumber(value);
  for (let i = 0; i < COMPACT.length; i++) {
    const [unit, suffix] = COMPACT[i];
    if (abs < unit) continue;
    const short = Number((value / unit).toPrecision(3));
    // 999,950 rounds to 1000k: say 1M instead.
    if (Math.abs(short) >= 1000 && i > 0) return `${Number((value / COMPACT[i - 1][0]).toPrecision(3))}${COMPACT[i - 1][1]}`;
    return `${short}${suffix}`;
  }
  return fmtNumber(value);
}

/**
 * A token length as k/M: binary steps when the number is a multiple of 1024 (32768 → 32k,
 * 1048576 → 1M), decimal otherwise (128000 → 128k), at most one decimal place.
 */
export function fmtTokens(n: number | null): string {
  if (n === null) return "—";
  const step = n % 1024 === 0 ? 1024 : 1000;
  const short = (x: number) => String(Math.round(x * 10) / 10);
  if (n >= step * step) return `${short(n / (step * step))}M`;
  if (n >= step) return `${short(n / step)}k`;
  return String(n);
}

/** Shows a secret exactly once, with copy. Parent decides when to drop it. */
export function SecretOnce({ secret }: { secret: string }) {
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(secret);
      setCopied(true);
    } catch {
      /* clipboard blocked: user can select the text */
    }
  };
  return (
    <div className="flex flex-col gap-3">
      <p className="rounded-md bg-warning-bg px-3 py-2 text-sm text-warning" role="alert">
        Copy this secret now. It is stored only as a hash and will never be shown again.
      </p>
      <div className="flex items-stretch gap-2">
        <code
          className="min-w-0 flex-1 select-all break-all rounded-md border bg-secondary px-2.5 py-2 font-mono"
          data-testid="secret-value"
          tabIndex={0}
        >
          {secret}
        </code>
        <Button type="button" variant="outline" onClick={copy}>
          {copied ? "Copied" : "Copy"}
        </Button>
      </div>
    </div>
  );
}

/** `hint` is static help behind a "?" next to the title; `badge` sits beside the heading, outside it. */
export function PageHeader({ title, hint, badge, actions }: { title: string; hint?: string; badge?: ReactNode; actions?: ReactNode }) {
  return (
    <header className="mb-5 flex flex-wrap items-start justify-between gap-4">
      <div className="min-w-0">
        <div className="flex items-center gap-2">
          <h1>{title}</h1>
          {badge}
          {hint && <HelpTip text={hint} label={title} />}
        </div>
      </div>
      {actions && <div className="flex flex-wrap items-center gap-2">{actions}</div>}
    </header>
  );
}

export const fmtDate = (iso: string | null) => (iso ? new Date(iso).toLocaleDateString() : "—");
export const fmtDateTime = (iso: string) => new Date(iso).toLocaleString();
