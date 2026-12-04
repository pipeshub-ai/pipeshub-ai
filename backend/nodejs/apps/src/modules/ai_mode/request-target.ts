/**
 * Where a provider's model client sends its requests, from
 * `contracts/ai-mode/provider-targets.json` (this module imports its
 * byte-identical copy so it ships in the build; Python reads its own copy).
 * - `"endpoint"`: to that configuration field; local only when declared and
 *   the address is private.
 * - `"self"`: the model runs inside PipesHub, in the calling process or in
 *   PipesHub's own model server for the builder (`selfServers`, the
 *   deployment's address, never the entry's); local without a declaration
 *   while that address is private. A self entry that names an `endpoint` is
 *   judged by it instead.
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
  if (field === null || !configuration || typeof configuration !== 'object') {
    return undefined;
  }
  return (configuration as Record<string, unknown>)[
    field === SELF ? 'endpoint' : field
  ];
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

/** Whether this model runs inside PipesHub and names no endpoint of its own: local with no declaration. */
export function runsInsidePipesHub(
  modelType: unknown,
  provider: unknown,
  configuration: unknown,
): boolean {
  if (targetField(modelType, provider) !== SELF) return false;
  const endpoint =
    configuration && typeof configuration === 'object'
      ? (configuration as Record<string, unknown>)['endpoint']
      : undefined;
  return !endpoint && selfServerIsLocal(modelType);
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
