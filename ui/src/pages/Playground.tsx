import { useQuery } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { streamText, type ModelMessage } from "ai";
import { ArrowDownIcon, ArrowUpIcon, BrainIcon, ChevronDownIcon, ChevronRightIcon, CircleHelpIcon, GlobeIcon, KeyRoundIcon, ClockIcon, GaugeIcon, HashIcon, SendIcon, SigmaIcon, SquareIcon, TimerIcon, TriangleAlertIcon, Trash2Icon, type LucideIcon } from "lucide-react";
import { Fragment, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";

import { api, type Schemas } from "../api";
import { playgroundProvider, type PlaygroundKey, type ResponseInfo } from "../api/playground";
import { PageHeader } from "../components/Bits";
import { KeyPill } from "../components/KeyPill";
import { Field, SelectField } from "../components/Form";
import { JsonEditor } from "../components/SchemaForm";
import { Alert, AlertDescription } from "../components/ui/alert";
import { Button } from "../components/ui/button";
import { Card } from "../components/ui/card";
import { CatalogSelect } from "../components/CatalogPicker";
import { Empty, EmptyDescription, EmptyHeader, EmptyTitle } from "../components/ui/empty";
import { Select, SelectContent, SelectGroup, SelectItem, SelectLabel, SelectTrigger, SelectValue } from "../components/ui/select";
import { Tooltip, TooltipContent, TooltipTrigger } from "../components/ui/tooltip";
import { Textarea } from "../components/ui/textarea";
import { useCan, useMe } from "../hooks";
import { docsUrl } from "../lib/docs";
import { ZoneBadge, useZone } from "../zone";
import type { Values } from "../lib/schema";
import { PageLoading } from "./Access";

interface Turn {
  id: number;
  role: "user" | "assistant";
  text: string;
  reasoning: string;
  error?: string;
  /** The answer arrived only in part. */
  warning?: string;
  requestId?: string | null;
  usage?: { input?: number; output?: number; total?: number };
  /** Time to the first streamed token, and output tokens per second after it (needs reported usage). */
  ttftMs?: number;
  tps?: number;
  /** How long the model reasoned: first reasoning token to first answer token (or the end). */
  reasoningMs?: number;
  /** First token to the end, and send to the end. */
  generationMs?: number;
  totalMs?: number;
  streaming?: boolean;
  /** The zone of the key this reply was sent with, fixed at send time. */
  zone?: string;
  /** A user turn whose reply failed: shown, but not sent again. */
  skip?: boolean;
}

const STORE = "lumewarp.playground";

const EXAMPLES = [
  "Explain why the sky is blue in two sentences.",
  "Write a Python function that checks whether a string is a palindrome.",
  "Summarize the pros and cons of microservices as a table.",
  "Translate \"Good morning, how are you?\" into Japanese and French.",
];

interface Choice {
  key?: string;
  model?: string;
  /** The key last used in each zone. */
  keys: Record<string, string>;
}

/** Reads `{ key, model, keys }` and the older `{ key, model }`; anything malformed falls back to defaults. */
function loadChoice(): Choice {
  try {
    const raw: unknown = JSON.parse(localStorage.getItem(STORE) ?? "{}");
    if (!raw || typeof raw !== "object") return { keys: {} };
    const r = raw as Record<string, unknown>;
    const keys: Record<string, string> = {};
    if (r.keys && typeof r.keys === "object" && !Array.isArray(r.keys)) {
      for (const [zone, id] of Object.entries(r.keys)) if (typeof id === "string") keys[zone] = id;
    }
    return { key: typeof r.key === "string" ? r.key : undefined, model: typeof r.model === "string" ? r.model : undefined, keys };
  } catch {
    return { keys: {} };
  }
}

function saveChoice(choice: Choice) {
  try {
    localStorage.setItem(STORE, JSON.stringify(choice));
  } catch {
    // Storage is a convenience only.
  }
}

type PlaygroundZoneInfo = Schemas["PlaygroundZone"];

const REASONS: Record<string, string> = {
  not_allowed: "the zone does not allow it",
  no_gateway_url: "the zone has no Playground gateway URL",
  no_key: "you have no usable key there",
};

export function Playground() {
  const me = useMe();
  const perms = useCan();
  const breakGlass = me.data?.kind === "break_glass";
  const zone = useZone();
  const info = useQuery({ queryKey: ["playground"], queryFn: api.playground, staleTime: 30_000, enabled: !breakGlass });
  const manageZones = perms.isInstallationAdmin ? (
    <Link to="/zones" className="font-medium text-primary underline-offset-4 hover:underline">
      Manage zones
    </Link>
  ) : null;
  // Fills the viewport below the sticky header block (--app-top, banner included) and main's padding, so the transcript scrolls inside it.
  return (
    <div className="flex flex-col lg:h-[calc(100dvh-var(--app-top,3.75rem)-3rem)] lg:min-h-[32rem]">
      <PageHeader title="Playground" />
      {breakGlass ? (
        <Alert data-testid="playground-break-glass">
          <AlertDescription>The Playground is not available in the emergency session: it chats as one of your own keys, and that session owns none.</AlertDescription>
        </Alert>
      ) : info.isPending || zone.isLoading ? (
        <PageLoading />
      ) : info.error ? (
        <Alert variant="destructive" data-testid="state-error">
          <AlertDescription>{info.error.message}</AlertDescription>
        </Alert>
      ) : !info.data.enabled ? (
        <Empty className="border" data-testid="playground-disabled">
          <EmptyHeader>
            <EmptyTitle>The Playground isn't set up yet</EmptyTitle>
            <EmptyDescription>
              {perms.isInstallationAdmin ? (
                <>
                  Give a zone a Playground gateway URL and allow the Playground there in {manageZones}; the control plane also needs{" "}
                  <code>LUMEWARP_ENCRYPTION_KEY</code>.
                </>
              ) : (
                "No zone offers the Playground yet. An installation admin has to give a zone a Playground gateway URL first."
              )}{" "}
              <a href={docsUrl("self-service/playground")} target="_blank" rel="noopener noreferrer">
                How the Playground works
              </a>
            </EmptyDescription>
          </EmptyHeader>
        </Empty>
      ) : info.data.keys.length === 0 ? (
        <>
          <ZoneNotice zones={info.data.zones} />
          <Empty className="border" data-testid="playground-no-keys">
            <EmptyHeader>
              <EmptyTitle>No usable key</EmptyTitle>
              <EmptyDescription>
                The Playground uses an active key of yours or of a service account you administer, in a zone that allows it. Create one in <Link to="/">Home</Link>.
              </EmptyDescription>
            </EmptyHeader>
          </Empty>
        </>
      ) : (
        <Chat keys={info.data.keys} zones={info.data.zones} reasoning={info.data.reasoning ?? {}} />
      )}
    </div>
  );
}

/**
 * Says why the header's zone cannot chat, and which zone still does. `keyZone` is the zone of the selected key
 * (absent when the caller has no key at all). A zone that became usable after the header switched to it does not
 * take over the chat, so the notice then says how to move there. Nothing when the zones agree or data is missing.
 */
function ZoneNotice({ zones, keyZone }: { zones: PlaygroundZoneInfo[] | undefined; keyZone?: string | null }) {
  const header = useZone();
  const perms = useCan();
  const entry = zones?.find((z) => z.id === header.id);
  if (!entry || (keyZone !== undefined && !keyZone)) return null;
  const name = (id: string) => header.zones.find((z) => z.id === id)?.name || id;
  if (entry.available && keyZone && keyZone !== entry.id) {
    return (
      <Alert className="mb-3" data-testid="playground-zone-unavailable">
        <AlertDescription>
          <p>
            Still chatting in {name(keyZone)}. Pick a key of {name(entry.id)} to chat there.
          </p>
        </AlertDescription>
      </Alert>
    );
  }
  if (entry.available || !entry.reason) return null;
  const action =
    entry.reason === "no_key" ? (
      <Link to="/" className="font-medium text-primary underline-offset-4 hover:underline">
        Create a key in Home
      </Link>
    ) : perms.isInstallationAdmin ? (
      <Link to="/zones" className="font-medium text-primary underline-offset-4 hover:underline">
        Manage zones
      </Link>
    ) : null;
  return (
    <Alert className="mb-3" data-testid="playground-zone-unavailable">
      <AlertDescription>
        <p>
          The Playground can't chat in {name(entry.id)}: {REASONS[entry.reason] ?? entry.reason}.{keyZone ? <> Still chatting in {name(keyZone)}.</> : null}
          {action && <> {action}.</>}
        </p>
      </AlertDescription>
    </Alert>
  );
}

/** The keys one may act as, grouped by zone; service-account keys name their team and account. */
function KeySelect({ keys, zones: info, value, onChange }: { keys: PlaygroundKey[]; zones: PlaygroundZoneInfo[] | undefined; value: string; onChange: (id: string) => void }) {
  const { zones } = useZone();
  const item = (key: PlaygroundKey) => (
    <SelectItem key={key.id} value={key.id}>
      <KeyRoundIcon aria-hidden="true" className="size-3.5 text-muted-foreground" />
      {key.name}
      <span className="text-muted-foreground">
        {key.owner_kind === "service_account" ? `${key.team_name} / ${key.service_account_name ?? "service account"}` : key.team_name}
      </span>
    </SelectItem>
  );
  const selected = keys.find((key) => key.id === value);
  const badge = (id: string, muted = false) => {
    const z = zones.find((x) => x.id === id);
    return <ZoneBadge zone={{ id, name: z?.name ?? "", color: z?.color ?? "gray" }} muted={muted} />;
  };
  // Zones in the header switcher's order; a key whose zone is not listed (archived) still gets a group.
  const names = [...new Set([...zones.map((z) => z.id), ...keys.map((key) => key.zone)])].filter((name) => keys.some((key) => key.zone === name));
  const unavailable = (info ?? []).filter((z) => !z.available && z.reason);
  return (
    <Field label="Key" hint="The request is limited and metered as this key, in its zone.">
      {(p) => (
        <Select value={value} onValueChange={onChange}>
          <SelectTrigger {...p} className="w-full min-w-0">
            <SelectValue>
              {selected && (
                <span className="flex min-w-0 items-center gap-2">
                  {selected.zone && badge(selected.zone)}
                  <KeyPill keyRef={selected} tooltip={false} />
                </span>
              )}
            </SelectValue>
          </SelectTrigger>
          <SelectContent position="popper">
            {names.map((name) => {
              const zone = zones.find((z) => z.id === name);
              const inZone = keys.filter((key) => key.zone === name);
              return (
                <SelectGroup key={name} data-testid={`playground-zone-${name}`}>
                  <SelectLabel>{zone?.name || name}</SelectLabel>
                  {inZone.map(item)}
                </SelectGroup>
              );
            })}
            {unavailable.length > 0 && (
              <SelectGroup data-testid="playground-zones-unavailable">
                <SelectLabel>Not available</SelectLabel>
                {unavailable.map((z) => (
                  <SelectItem key={z.id} value={`unavailable:${z.id}`} disabled data-testid={`playground-unavailable-${z.id}`}>
                    {badge(z.id, true)}
                    <span className="text-muted-foreground">{z.reason === "no_key" ? "no key of yours" : z.reason === "no_gateway_url" ? "no gateway URL" : "not allowed"}</span>
                  </SelectItem>
                ))}
              </SelectGroup>
            )}
          </SelectContent>
        </Select>
      )}
    </Field>
  );
}

function Chat({ keys, zones, reasoning }: { keys: PlaygroundKey[]; zones: PlaygroundZoneInfo[] | undefined; reasoning: Record<string, Schemas["PlaygroundReasoning"]> }) {
  const header = useZone();
  const saved = useMemo(loadChoice, []);
  // The key last used in each zone; read on a header switch, written on every change.
  // The older format knew one key: it counts as the remembered key of its own zone.
  const remembered = useRef<Record<string, string>>(
    (() => {
      const last = keys.find((k) => k.id === saved.key);
      return last?.zone && !saved.keys[last.zone] ? { ...saved.keys, [last.zone]: last.id } : saved.keys;
    })(),
  );
  const inZone = (zoneId: string) => keys.find((k) => k.zone === zoneId && k.id === remembered.current[zoneId]) ?? keys.find((k) => k.zone === zoneId);
  const [keyId, setKeyId] = useState(() => inZone(header.id)?.id ?? (keys.some((k) => k.id === saved.key) ? saved.key! : keys[0]!.id));
  // A refetch can drop the selected key (revoked, expired): the header zone's key takes over, else any key.
  const key = keys.find((k) => k.id === keyId) ?? inZone(header.id) ?? keys[0]!;
  const [model, setModel] = useState(() => (key.models.includes(saved.model ?? "") ? saved.model! : (key.models[0] ?? "")));
  const [effort, setEffort] = useState<string | undefined>(undefined);
  const levels = reasoning[model];
  // A level the newly chosen model does not map falls back to its default.
  const chosenEffort = effort !== undefined && levels?.levels.includes(effort) ? effort : undefined;
  const [extra, setExtra] = useState<Values>({});
  const [extraProblem, setExtraProblem] = useState<string | null>(null);
  const [turns, setTurns] = useState<Turn[]>([]);
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const abort = useRef<AbortController | null>(null);
  const nextId = useRef(1);
  const end = useRef<HTMLDivElement>(null);
  const input = useRef<HTMLTextAreaElement>(null);

  useEffect(() => {
    if (key.zone) remembered.current[key.zone] = key.id;
    saveChoice({ key: key.id, model, keys: remembered.current });
  }, [model, key.zone, key.id]);
  useEffect(() => {
    if (key.id === keyId) return;
    setKeyId(key.id);
    if (!key.models.includes(model)) setModel(key.models[0] ?? "");
  }, [key.id, keyId]);
  useEffect(
    () => () => {
      abort.current?.abort();
    },
    [],
  );
  useEffect(() => {
    end.current?.scrollIntoView?.({ block: "end" });
  }, [turns]);

  const { setZone } = useZone();
  const chooseKey = (id: string) => {
    setKeyId(id);
    const next = keys.find((k) => k.id === id);
    // The request goes through the key's zone, so the header follows it.
    if (next) setZone(next.zone);
    if (next && !next.models.includes(model)) setModel(next.models[0] ?? "");
  };

  // The user switched the header: follow it to that zone's key. A zone without a usable key keeps the key (the notice says so).
  const prevZone = useRef(header.id);
  useEffect(() => {
    if (prevZone.current === header.id) return;
    prevZone.current = header.id;
    if (key.zone === header.id) return;
    const next = inZone(header.id);
    if (!next) return;
    setKeyId(next.id);
    if (!next.models.includes(model)) setModel(next.models[0] ?? "");
  }, [header.id]);

  const patch = (id: number, change: Partial<Turn>) =>
    setTurns((all) => all.map((t) => (t.id === id ? { ...t, ...change } : t)));

  async function send() {
    const text = draft.trim();
    if (!text || busy || !model || extraProblem) return;
    const user: Turn = { id: nextId.current++, role: "user", text, reasoning: "" };
    const reply: Turn = { id: nextId.current++, role: "assistant", text: "", reasoning: "", streaming: true, zone: key.zone };
    const history: ModelMessage[] = [
      ...turns.filter((t) => !t.skip && !t.error && t.text).map((t) => ({ role: t.role, content: t.text }) as ModelMessage),
      { role: "user", content: text },
    ];
    setTurns((all) => [...all, user, reply]);
    setDraft("");
    setBusy(true);
    const controller = new AbortController();
    abort.current = controller;
    const seen: ResponseInfo = {};
    let answer = "";
    let thinking = "";
    const started = performance.now();
    let first: number | undefined;
    let reasoningStart: number | undefined;
    let reasoningDone = false;
    const endReasoning = () => {
      if (reasoningStart === undefined || reasoningDone) return;
      reasoningDone = true;
      patch(reply.id, { reasoningMs: performance.now() - reasoningStart });
    };
    let output: number | undefined;
    const timing = () => {
      const end = performance.now();
      if (first === undefined) return { totalMs: end - started };
      const seconds = (end - first) / 1000;
      return {
        ttftMs: first - started,
        generationMs: end - first,
        totalMs: end - started,
        tps: output !== undefined && seconds > 0 ? output / seconds : undefined,
      };
    };
    try {
      const result = streamText({
        model: playgroundProvider(key.id, seen, chosenEffort === undefined ? extra : { reasoning_effort: chosenEffort, ...extra }).chatModel(model),
        messages: history,
        abortSignal: controller.signal,
        maxRetries: 0,
      });
      for await (const part of result.fullStream) {
        if ((part.type === "text-delta" || part.type === "reasoning-delta") && part.text && first === undefined) {
          first = performance.now();
        }
        if (part.type === "reasoning-delta" && part.text && reasoningStart === undefined) reasoningStart = performance.now();
        if (part.type === "text-delta" && part.text) endReasoning();
        if (part.type === "text-delta") {
          // Models often open with blank lines or spaces; they are not part of the answer.
          answer = (answer + part.text).trimStart();
          patch(reply.id, { text: answer });
        } else if (part.type === "reasoning-delta") {
          thinking = (thinking + part.text).trimStart();
          patch(reply.id, { reasoning: thinking });
        } else if (part.type === "finish") {
          const u = part.totalUsage;
          output = u.outputTokens;
          if (u.totalTokens !== undefined || u.inputTokens !== undefined) {
            patch(reply.id, { usage: { input: u.inputTokens, output: u.outputTokens, total: u.totalTokens } });
          }
        } else if (part.type === "error") {
          throw part.error;
        }
      }
      endReasoning();
      patch(reply.id, { streaming: false, requestId: seen.requestId, ...timing() });
    } catch (err) {
      endReasoning();
      if (controller.signal.aborted) {
        patch(reply.id, { streaming: false, requestId: seen.requestId, ...timing() });
      } else {
        const message = seen.error ?? describe(err);
        if (answer && seen.status !== undefined && seen.status < 400) {
          // The answer was streaming and the connection broke: keep what arrived, and keep the turn.
          patch(reply.id, { streaming: false, warning: `The response stopped before it finished: ${message}`, requestId: seen.requestId, ...timing() });
        } else {
          patch(reply.id, { streaming: false, error: message, requestId: seen.requestId });
          patch(user.id, { skip: true });
        }
      }
    } finally {
      setBusy(false);
      abort.current = null;
    }
  }

  return (
    <>
    <ZoneNotice zones={zones} keyZone={key.zone ?? null} />
    <div className="grid min-h-0 min-w-0 flex-1 gap-4 lg:grid-cols-[22rem_minmax(0,1fr)] lg:grid-rows-[minmax(0,1fr)]">
      <Card className="min-h-0 gap-4 overflow-y-auto p-4" data-testid="playground-settings">
        <KeySelect keys={keys} zones={zones} value={key.id} onChange={chooseKey} />
        <CatalogSelect label="Model" value={model} onChange={setModel} scope={key.models} placeholder={key.models.length ? "Select a model…" : "No models"} disabled={key.models.length === 0} />
        {levels && (
          <SelectField
            label="Reasoning effort"
            value={chosenEffort}
            onChange={setEffort}
            unset={{ label: levels.default_level ? `Model default (${levels.default_level})` : "Model default", onSelect: () => setEffort(undefined) }}
            options={levels.levels.map((l) => ({ value: l, label: l }))}
          />
        )}
        <JsonEditor
          label="Request body (JSON)"
          hint="Merged into every request; model, messages and stream are set by the playground."
          value={extra}
          onChange={setExtra}
          onProblem={setExtraProblem}
        />
      </Card>

      <Card className="h-[70dvh] min-w-0 gap-0 p-0 lg:h-auto" data-testid="playground-chat">
        <div className="flex items-center justify-between gap-2 border-b px-4 py-2">
          <span className="flex min-w-0 items-center gap-2 text-sm text-muted-foreground">
            <span className="truncate">{model || "No model"}</span>
            {key.zone && <ChatZone zoneId={key.zone} />}
          </span>
          <Button type="button" variant="ghost" size="sm" onClick={() => setTurns([])} disabled={busy || turns.length === 0}>
            <Trash2Icon aria-hidden="true" /> Clear
          </Button>
        </div>
        <div className="relative flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto p-4" role="log" aria-label="Transcript" aria-live="polite">
          {turns.length === 0 && (
            <div className="m-auto flex max-w-xl flex-col items-center gap-3" data-testid="example-prompts">
              <p className="m-0 text-sm text-muted-foreground">Send a message, or start from one of these.</p>
              <div className="flex flex-wrap justify-center gap-2">
                {EXAMPLES.map((example) => (
                  <Button
                    key={example}
                    type="button"
                    variant="outline"
                    size="sm"
                    className="h-auto py-1.5 font-normal whitespace-normal"
                    onClick={() => {
                      setDraft(example);
                      input.current?.focus();
                    }}
                  >
                    {example}
                  </Button>
                ))}
              </div>
            </div>
          )}
          {turns.map((t) => (
            <Message key={t.id} turn={t} />
          ))}
          <div ref={end} />
        </div>
        <div className="border-t p-4">
          <div className="relative">
            <Textarea
              ref={input}
              aria-label="Message"
              rows={2}
              placeholder="Message"
              className="max-h-48 pr-12"
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                  e.preventDefault();
                  void send();
                }
              }}
            />
            {busy ? (
              <Button type="button" size="icon" variant="outline" aria-label="Stop" className="absolute right-2 bottom-2 size-8" onClick={() => abort.current?.abort()}>
                <SquareIcon aria-hidden="true" />
              </Button>
            ) : (
              <Button type="button" size="icon" aria-label="Send" className="absolute right-2 bottom-2 size-8" onClick={() => void send()} disabled={!draft.trim() || !model || !!extraProblem}>
                <SendIcon aria-hidden="true" />
              </Button>
            )}
          </div>
        </div>
      </Card>
    </div>
    </>
  );
}

/** The zone the next request goes through, with the gateway the control plane forwards to. */
function ChatZone({ zoneId }: { zoneId: string }) {
  const { zones } = useZone();
  const z = zones.find((x) => x.id === zoneId);
  const url = z?.playground_gateway_url;
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button type="button" variant="ghost" size="sm" className="h-6 shrink-0 px-1.5 text-xs font-normal text-foreground" data-testid="playground-chat-zone">
          <ZoneBadge zone={{ id: zoneId, name: z?.name ?? "", color: z?.color ?? "gray" }} />
        </Button>
      </TooltipTrigger>
      <TooltipContent className="max-w-none">
        <span className="block">Requests go through zone {z?.name || zoneId}'s Playground gateway</span>
        {url && <span className="block whitespace-nowrap">{url}</span>}
      </TooltipContent>
    </Tooltip>
  );
}

function Message({ turn }: { turn: Turn }) {
  const [open, setOpen] = useState(false);
  if (turn.role === "user") {
    return (
      <div className="ml-auto max-w-[85%] rounded-lg bg-primary px-3 py-2 text-sm whitespace-pre-wrap text-primary-foreground" data-testid="turn-user">
        {turn.text}
      </div>
    );
  }
  const usage = turn.usage;
  const thinking = turn.streaming && turn.reasoningMs === undefined;
  return (
    <div className="flex max-w-[85%] min-w-0 flex-col gap-1.5" data-testid="turn-assistant">
      {turn.reasoning && (
        <div className="overflow-hidden rounded-lg border border-dashed text-xs text-muted-foreground">
          <Button type="button" variant="ghost" size="sm" className="h-7 w-full justify-start rounded-none px-2.5 text-xs font-normal text-muted-foreground" aria-expanded={open} onClick={() => setOpen(!open)}>
            <BrainIcon aria-hidden="true" className={thinking ? "animate-pulse" : undefined} />
            {thinking ? "Thinking…" : `Thought for ${formatSeconds(turn.reasoningMs)}`}
            {open ? <ChevronDownIcon aria-hidden="true" className="ml-auto" /> : <ChevronRightIcon aria-hidden="true" className="ml-auto" />}
          </Button>
          {open && (
            <p className="m-0 max-h-64 overflow-y-auto border-t px-3 py-2 leading-relaxed whitespace-pre-wrap" data-testid="reasoning-text">
              {turn.reasoning}
            </p>
          )}
        </div>
      )}
      {(turn.text || turn.streaming) && (
        <div className="rounded-lg bg-muted px-3 py-2 text-sm" data-testid="assistant-text">
          {turn.text ? <Markdown text={turn.text} /> : "…"}
        </div>
      )}
      {turn.error && (
        <Alert variant="destructive" data-testid="turn-error">
          <AlertDescription>{turn.error}</AlertDescription>
        </Alert>
      )}
      {turn.warning && (
        <p className="m-0 flex items-center gap-1.5 text-xs text-amber-600 dark:text-amber-400" data-testid="turn-warning">
          <TriangleAlertIcon className="size-3.5 shrink-0" aria-hidden="true" />
          {turn.warning}
        </p>
      )}
      {!turn.streaming && (turn.ttftMs !== undefined || turn.requestId || usage) && (
        <div className="flex flex-wrap items-center gap-x-3 text-xs text-muted-foreground" data-testid="turn-meta">
          {turn.ttftMs !== undefined && (
            <span className="inline-flex items-center gap-1">
              <TimerIcon className="size-3.5" aria-hidden="true" />
              TTFT {Math.round(turn.ttftMs)} ms
            </span>
          )}
          {turn.tps !== undefined && (
            <span className="inline-flex items-center gap-1">
              <GaugeIcon className="size-3.5" aria-hidden="true" />
              {turn.tps.toFixed(1)} tok/s
            </span>
          )}
          {(turn.requestId || usage || turn.totalMs !== undefined) && (
            <Tooltip>
              <TooltipTrigger asChild>
                <Button type="button" variant="ghost" size="icon" aria-label="Response details" className="-ml-2 size-5 rounded-full text-muted-foreground hover:text-foreground">
                  <CircleHelpIcon className="size-3.5" aria-hidden="true" />
                </Button>
              </TooltipTrigger>
              <TooltipContent className="max-w-none">
                <Details turn={turn} />
              </TooltipContent>
            </Tooltip>
          )}
          <span className="sr-only">
            <Details turn={turn} />
          </span>
        </div>
      )}
    </div>
  );
}

function formatSeconds(ms: number | undefined) {
  return ms === undefined ? "a moment" : `${(ms / 1000).toFixed(1)}s`;
}

/** An error with its causes, so "Failed to process successful response" says what failed. */
function describe(err: unknown): string {
  const parts: string[] = [];
  for (let e: unknown = err; e && parts.length < 4; e = (e as { cause?: unknown }).cause) {
    parts.push(e instanceof Error ? e.message : String(e));
    if (!(e instanceof Error)) break;
  }
  return parts.join(": ");
}

const ms = (v: number) => (v < 1000 ? `${Math.round(v)} ms` : `${(v / 1000).toFixed(2)} s`);

function Details({ turn }: { turn: Turn }) {
  const { requestId, usage } = turn;
  const zoneId = turn.zone;
  const { zones } = useZone();
  const zone = zones.find((z) => z.id === zoneId);
  const rows: [LucideIcon, string, ReactNode][] = [];
  if (turn.ttftMs !== undefined) rows.push([TimerIcon, "Time to first token", ms(turn.ttftMs)]);
  if (turn.generationMs !== undefined) rows.push([GaugeIcon, "Generation time", ms(turn.generationMs)]);
  if (turn.totalMs !== undefined) rows.push([ClockIcon, "Total time", ms(turn.totalMs)]);
  if (usage) {
    rows.push([ArrowUpIcon, "Input tokens", usage.input ?? "?"]);
    rows.push([ArrowDownIcon, "Output tokens", usage.output ?? "?"]);
    if (usage.total !== undefined) rows.push([SigmaIcon, "Total tokens", usage.total]);
  }
  if (zoneId) rows.push([GlobeIcon, "Zone", zone?.name || zoneId]);
  if (requestId) rows.push([HashIcon, "Request id", <code className="whitespace-nowrap">{requestId}</code>]);
  return (
    <span className="grid grid-cols-[auto_auto_auto] items-center gap-x-2 gap-y-1">
      {rows.map(([Icon, label, value]) => (
        <Fragment key={label}>
          <Icon className="size-3.5 opacity-70" aria-hidden="true" />
          <span>{label}</span>
          <span className="text-right whitespace-nowrap tabular-nums">{value}</span>
        </Fragment>
      ))}
    </span>
  );
}

/** Model output as GitHub-flavoured Markdown; raw HTML in it is shown as text, never rendered. */
function Markdown({ text }: { text: string }) {
  return (
    <div className="prose prose-sm max-w-none dark:prose-invert prose-pre:bg-background prose-pre:text-foreground prose-code:before:content-none prose-code:after:content-none [&>:first-child]:mt-0 [&>:last-child]:mb-0">
      <ReactMarkdown remarkPlugins={[remarkGfm]}>{text}</ReactMarkdown>
    </div>
  );
}
