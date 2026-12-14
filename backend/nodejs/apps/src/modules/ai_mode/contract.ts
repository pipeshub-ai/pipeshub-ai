/**
 * The AI-mode contract: what each mode allows, and which settings an admin may
 * override. `profiles.json` is a byte-identical copy of
 * `contracts/ai-mode/profiles.json` (a cohesion test keeps them equal); it is
 * imported, so it ships inside `dist`.
 */
import profiles from './profiles.json';

export type AiMode = 'cloud' | 'cpu' | 'gpu_small' | 'gpu_large';
export type Liveness = 'live' | 'live_per_record' | 'restart' | 'reindex';

export interface ModePolicy {
  locality: 'any' | 'local_only';
  builtAgents: boolean;
  agentChatMode: 'agent' | 'quick';
  sideCalls: string[];
  webSearchDefault: boolean;
  indexing: Record<string, boolean>;
  promptProfile: 'standard' | 'compact_plus' | 'compact';
  retrieval: {
    rerankTopN: number | null;
    keepMax: number | null;
    sparseList: boolean;
  };
  rerankerClass: string;
  ocrClass: string;
  reasoning: string;
}

interface ModeProfile {
  private: boolean;
  requires: string[];
  policy: ModePolicy;
}

export interface OverrideSpec {
  type: 'bool' | 'int' | 'enum';
  values?: string[];
  min?: number;
  max?: number;
  liveness: Liveness;
  modes: '*' | 'private';
  policy: string;
  consumer?: string;
}

interface Contract {
  contractVersion: number;
  modes: Record<AiMode, ModeProfile>;
  order: AiMode[];
  overrides: Record<string, OverrideSpec>;
  repoint: {
    targets: string[];
    unresolvedOnly: string[];
    neverMoved: string[];
  };
  deploymentOnly: Record<
    string,
    { default?: boolean; values?: string[]; liveness: Liveness }
  >;
}

const CONTRACT = profiles as unknown as Contract;

export const CONTRACT_VERSION: number = CONTRACT.contractVersion;
/** Every mode, cloud first and then the Private modes in their order. */
export const AI_MODES: readonly AiMode[] = ['cloud', ...CONTRACT.order];
export const PRIVATE_MODES: readonly AiMode[] = CONTRACT.order;
export const OVERRIDES: Readonly<Record<string, OverrideSpec>> =
  CONTRACT.overrides;
export const REPOINT = CONTRACT.repoint;
export const DEPLOYMENT_ONLY = CONTRACT.deploymentOnly;

export type Overrides = Record<string, boolean | number | string>;

export function isAiMode(value: unknown): value is AiMode {
  return (
    typeof value === 'string' && (AI_MODES as readonly string[]).includes(value)
  );
}

export function isPrivateMode(mode: unknown): boolean {
  return isAiMode(mode) && CONTRACT.modes[mode].private;
}

export function requiredModelTypes(mode: AiMode): readonly string[] {
  return CONTRACT.modes[mode].requires;
}

const clone = <T>(value: T): T => JSON.parse(JSON.stringify(value)) as T;

/** Why one override cannot be applied to `mode`, or null when it can. */
function overrideProblem(
  mode: AiMode,
  key: string,
  value: unknown,
): string | null {
  const spec = OVERRIDES[key];
  if (!spec) return `${key} is not a setting a mode can override`;
  if (spec.modes === 'private' && !isPrivateMode(mode)) {
    return `${key} can only be set in a private mode`;
  }
  switch (spec.type) {
    case 'bool':
      return typeof value === 'boolean' ? null : `${key} must be true or false`;
    case 'int':
      return typeof value === 'number' &&
        Number.isInteger(value) &&
        value >= (spec.min ?? Number.MIN_SAFE_INTEGER) &&
        value <= (spec.max ?? Number.MAX_SAFE_INTEGER)
        ? null
        : `${key} must be a whole number from ${spec.min} to ${spec.max}`;
    case 'enum':
      return typeof value === 'string' && (spec.values ?? []).includes(value)
        ? null
        : `${key} must be one of ${(spec.values ?? []).join(', ')}`;
    default:
      return `${key} has a type this version does not know`;
  }
}

/** Every problem with a requested set of overrides; empty when the whole set applies to `mode`. */
export function validateOverrides(mode: AiMode, overrides: unknown): string[] {
  if (
    overrides === null ||
    typeof overrides !== 'object' ||
    Array.isArray(overrides)
  ) {
    return ['overrides must be an object'];
  }
  return Object.entries(overrides as Record<string, unknown>)
    .map(([key, value]) => overrideProblem(mode, key, value))
    .filter((problem): problem is string => problem !== null)
    .sort();
}

/**
 * The stored overrides that still apply to `mode`. A value this version does not
 * know, or one out of range (written by a newer release), is dropped, never fatal.
 */
export function applicableOverrides(
  mode: AiMode,
  overrides: unknown,
): Overrides {
  if (!overrides || typeof overrides !== 'object' || Array.isArray(overrides)) {
    return {};
  }
  const out: Overrides = {};
  for (const [key, value] of Object.entries(
    overrides as Record<string, unknown>,
  )) {
    if (overrideProblem(mode, key, value) === null) {
      out[key] = value as boolean | number | string;
    }
  }
  return out;
}

function setPath(
  target: Record<string, unknown>,
  path: string,
  value: unknown,
): void {
  const parts = path.split('.');
  const leaf = parts.pop() ?? '';
  let node = target;
  for (const part of parts) {
    node = node[part] as Record<string, unknown>;
  }
  node[leaf] = value;
}

/** What `mode` allows once the applicable `overrides` are applied. */
export function policyFor(mode: AiMode, overrides: unknown = {}): ModePolicy {
  const policy = clone(CONTRACT.modes[mode].policy);
  for (const [key, value] of Object.entries(
    applicableOverrides(mode, overrides),
  )) {
    const override = OVERRIDES[key];
    if (!override) continue;
    setPath(
      policy as unknown as Record<string, unknown>,
      override.policy,
      value,
    );
  }
  return policy;
}

/** A policy as dotted paths to values (`retrieval.rerankTopN`, `indexing.classify`, ...). */
export function flattenPolicy(policy: ModePolicy): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  const walk = (prefix: string, value: unknown): void => {
    if (value && typeof value === 'object' && !Array.isArray(value)) {
      for (const [key, inner] of Object.entries(
        value as Record<string, unknown>,
      )) {
        walk(prefix ? `${prefix}.${key}` : key, inner);
      }
      return;
    }
    out[prefix] = value;
  };
  walk('', policy);
  return out;
}

/** How soon a change to the policy path takes effect: the override's declared liveness, else live. */
export function livenessOf(policyPath: string): Liveness {
  return (
    Object.values(OVERRIDES).find((spec) => spec.policy === policyPath)
      ?.liveness ?? 'live'
  );
}
