import { canonicalJson } from '../contracts/canonical-json';

type Json = Record<string, unknown>;

/**
 * What an erased run keeps of its pinned spec: ids, enums, digests, limits, the model route and the tool grants, which the
 * budget ledger, the run lists and the policy views still read. A list of what stays, not of what goes, so a field a later
 * build pins is erased until it is named here.
 */
const KEPT_SPEC = [
  'schemaVersion',
  'harnessMajor',
  'foldVersion',
  'runKind',
  'executor',
  'principalRef',
  'model',
  'grants',
  'budgets',
  'capabilitiesDigest',
  'pins',
] as const;
const KEPT_EXTENSION = [
  'agent',
  'chat',
  'model',
  'via',
  'surface',
  'release',
] as const;
const EXTENSION = 'x.pipeshub';

const objectOf = (value: unknown): Json =>
  typeof value === 'object' && value !== null && !Array.isArray(value)
    ? (value as Json)
    : {};

const pick = (from: Json, keys: readonly string[]): Json =>
  Object.fromEntries(
    keys
      .filter((key) => from[key] !== undefined)
      .map((key) => [key, from[key]]),
  );

/** The engine's profile names the skills it may mount; an empty list still reads as "no other skill". */
function withoutSkillNames(executor: Json): Json {
  const engine = objectOf(executor['engine']);
  const profile = objectOf(engine['profile']);
  if (!Array.isArray(profile['skills'])) return executor;
  return {
    ...executor,
    engine: { ...engine, profile: { ...profile, skills: [] } },
  };
}

function erasedSpec(spec: Json): Json {
  const extensions = objectOf(spec['extensions']);
  const extension = objectOf(extensions[EXTENSION]);
  return {
    ...pick(spec, KEPT_SPEC),
    ...(spec['executor'] !== undefined
      ? { executor: withoutSkillNames(objectOf(spec['executor'])) }
      : {}),
    ...(extensions[EXTENSION] !== undefined
      ? {
          extensions: {
            [EXTENSION]: {
              ...pick(extension, KEPT_EXTENSION),
              // Required by the extension's schema, so emptied where the rest is dropped.
              knowledge: {
                apps: [],
                kb: [],
                strictScope:
                  objectOf(extension['knowledge'])['strictScope'] === true,
              },
              mcp: [],
              skills: [],
              mounts: [],
            },
          },
        }
      : {}),
  };
}

/**
 * The pin (canonical JSON, as a run stores it) of a run whose conversation was erased. It stays a spec `readPinnedSpec`
 * reads, under its own `specDigest`: that is the pin's identity and nothing recomputes it. Erasing it again returns the
 * same text. Null: the stored text is no pin, so none of it can be kept.
 */
export function erasedPin(stored: string): string | null {
  let pin: Json;
  try {
    pin = objectOf(JSON.parse(stored));
  } catch {
    return null;
  }
  if (pin['spec'] === undefined) return null;
  return canonicalJson({
    ...pick(pin, ['specDigest', 'capabilities', 'capabilitiesDigest']),
    spec: erasedSpec(objectOf(pin['spec'])),
  });
}
