import { ApiError } from "../api";

/*
 * Test now, shared by the upstream and model forms and the list actions.
 *
 * A saved upstream or deployment is always probed by a gateway of its zone with the saved
 * configuration. An unsaved form can only be probed directly by the control plane, which is
 * possible in the default zone alone; elsewhere the form must be saved first.
 */

export type TestPath =
  | { kind: "saved" }
  | { kind: "unsaved" }
  /** Disabled; `reason` is shown beside the button, `null` while something is still loading. */
  | { kind: "blocked"; reason: string | null };

export const SAVE_FIRST_PLUGIN = "an auth plugin runs on a gateway with the saved configuration.";
export const SAVE_FIRST_ZONE = "Test now in this zone runs on one of its gateways with the saved configuration.";

/**
 * Which endpoint Test now uses. `saved` is a saved, unmodified entity (a model: also deployed in this
 * zone). `thing` names what must be saved first ("upstream" or "model").
 */
export function testPath(args: { saved: boolean; plugin: boolean; zonesLoading: boolean; defaultZone: boolean; thing: string }): TestPath {
  if (args.saved) return { kind: "saved" };
  if (args.plugin) return { kind: "blocked", reason: `Save the ${args.thing} first: Test now for ${SAVE_FIRST_PLUGIN}` };
  if (args.zonesLoading) return { kind: "blocked", reason: null };
  if (!args.defaultZone) return { kind: "blocked", reason: `Save the ${args.thing} first: ${SAVE_FIRST_ZONE}` };
  return { kind: "unsaved" };
}

/** The server's own explanation for a probe refusal, kept as one inline sentence. */
export function savedTestError(error: unknown): string {
  if (!(error instanceof ApiError)) return error instanceof Error ? error.message : String(error);
  if (error.code === "no_gateway_for_probe") return `No connected gateway in this zone can run this probe: ${error.message}`;
  if (error.code === "probe_timeout") return "The gateway did not answer within the probe timeout.";
  if (error.code === "probe_gateway_gone") return "The gateway disconnected before it answered; test again.";
  return error.message;
}

const PROBE_ERROR: Record<string, string> = {
  not_found: "The gateway has not applied the saved upstream version yet; test again in a moment.",
  not_found_model: "The gateway has not applied the saved model version yet; test again in a moment.",
  config: "The gateway's current config does not include this plugin or target, or it cannot use the credential (a missing environment variable or encryption key).",
  auth: "The auth plugin failed to produce a credential.",
  connect: "The gateway could not connect to the upstream.",
  timeout: "The upstream did not answer within its timeout.",
  protocol: "The upstream answered with an unexpected protocol.",
};

/** A fixed gateway probe error class as readable text; `undefined` when there is none. */
export function probeErrorText(error: string | null | undefined): string | undefined {
  return error ? (PROBE_ERROR[error] ?? error) : undefined;
}

/** The credential a gateway used, as the tail of "Tested by gateway <id> with …". */
const GATEWAY_CREDENTIAL: Record<string, string> = {
  plugin: "the saved auth plugin",
  stored: "the stored key",
  env: "the variable from the gateway's environment",
  none: "no key",
};

/** One sentence naming the gateway that probed and the credential it used. */
export function gatewayCredentialText(gatewayId: string, credential: string): string {
  return `Tested by gateway ${gatewayId} with ${GATEWAY_CREDENTIAL[credential] ?? credential}.`;
}

/** The outcome of a probe in one toast line (list actions). */
export function probeLine(probe: { ok: boolean; status: number | null; error?: string | null; latency_ms: number }): string {
  if (probe.ok) return `OK · HTTP ${probe.status} · ${probe.latency_ms} ms`;
  return `${probe.status !== null ? `HTTP ${probe.status}` : (probeErrorText(probe.error) ?? "Failed")} · ${probe.latency_ms} ms`;
}
