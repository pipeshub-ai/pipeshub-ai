/**
 * Where a provider's model client sends its requests, from
 * `contracts/ai-mode/provider-targets.json` (this module imports its
 * byte-identical copy so it ships in the build; Python reads its own copy).
 * - `"endpoint"`: to that configuration field; local only when declared and
 *   the address is private.
 * - `"self"`: the model runs inside PipesHub, in the calling process or in
 *   PipesHub's own model server for the builder (`selfServers`, the
 *   deployment's address, never the entry's); local without a declaration
 *   while that address is private. The entry's own `endpoint`, if any, is
 *   never read: those clients do not read it.
 * - null, an unknown provider or a model type with no builder: never local,
 *   whatever the entry's `endpoint` says.
 */
import TABLE from './provider-targets.json';
import { isLocalEndpoint } from './locality';

interface ProviderTargets {
  builders: Record<string, { modelTypes: string[]; source: string }>;
  selfServers: Record<string, { env: string; default: string }>;
  targets: Record<string, Record<string, string | null>>;
}

export const SELF = 'self';

const PROVIDER_TARGETS: ProviderTargets = TABLE;

// Fireworks embeddings fall back to the vendor's address for an endpoint that is
// not a full http(s) URL (Python `_fireworks_base_url`), so only a full URL can
// keep them local.
const FULL_URL_ONLY = new Set(['embedding/fireworks']);
const FULL_URL = /^https?:\/\//i;

/** The client builder that serves `modelType` (`chat` for llm, slm, reasoning and multiModal), or null. */
export function builderFor(modelType: unknown): string | null {
  if (typeof modelType !== 'string') return null;
  for (const [name, spec] of Object.entries(PROVIDER_TARGETS.builders)) {
    if (spec.modelTypes.includes(modelType)) return name;
  }
  return null;
}

/** The field `provider`'s client for `modelType` sends requests to; null for a fixed vendor address or an unknown pair. */
export function targetField(
  modelType: unknown,
  provider: unknown,
): string | null {
  const builder = builderFor(modelType);
  if (builder === null || typeof provider !== 'string') return null;
  const targets = PROVIDER_TARGETS.targets[builder] ?? {};
  // Own keys only: a provider id such as `__proto__` names nothing.
  if (!Object.prototype.hasOwnProperty.call(targets, provider)) return null;
  const field = targets[provider];
  return typeof field === 'string' ? field : null;
}

/** The address requests to this model go to, as configured; undefined when no field the admin sets decides it. */
export function targetAddress(
  modelType: unknown,
  provider: unknown,
  configuration: unknown,
): unknown {
  const field = targetField(modelType, provider);
  if (
    field === null ||
    field === SELF ||
    !configuration ||
    typeof configuration !== 'object'
  ) {
    return undefined;
  }
  const address = (configuration as Record<string, unknown>)[field];
  if (
    FULL_URL_ONLY.has(`${builderFor(modelType) ?? ''}/${String(provider)}`) &&
    !(typeof address === 'string' && FULL_URL.test(address))
  ) {
    return undefined;
  }
  return address;
}

/** Whether PipesHub's own model server for `modelType`'s builder is at a private address; true when the builder runs models in process. */
export function selfServerIsLocal(modelType: unknown): boolean {
  const builder = builderFor(modelType);
  const server =
    builder !== null &&
    Object.prototype.hasOwnProperty.call(PROVIDER_TARGETS.selfServers, builder)
      ? PROVIDER_TARGETS.selfServers[builder]
      : undefined;
  if (server === undefined) return true;
  return isLocalEndpoint(process.env[server.env] || server.default);
}

/** Whether this model runs inside PipesHub on a private server: local with no declaration, whatever its `endpoint` says. */
export function runsInsidePipesHub(
  modelType: unknown,
  provider: unknown,
  // Kept so callers pass the entry as they do to `sendsToLocalAddress`; a self client never reads it.
  _configuration?: unknown,
): boolean {
  return (
    targetField(modelType, provider) === SELF && selfServerIsLocal(modelType)
  );
}

/** Whether calls of `modelType` to this provider and configuration reach a private address, or stay inside PipesHub. */
export function sendsToLocalAddress(
  modelType: unknown,
  provider: unknown,
  configuration: unknown,
): boolean {
  return (
    runsInsidePipesHub(modelType, provider, configuration) ||
    isLocalEndpoint(targetAddress(modelType, provider, configuration))
  );
}
