// The settings an admin may override on top of a mode, read from the AI mode contract
// (`contracts/ai-mode/profiles.json`, `overrides`). A setting of a type this build does not
// know is listed read-only; one with no recognisable shape is left out.
import contract from '@/lib/contracts/ai-mode/profiles.json';
import { isPrivateAiMode, readLiveness, type AiModeLiveness, type AiModeOverrides } from './ai-mode-types';

export type AiModeOverrideType = 'bool' | 'int' | 'enum' | 'unavailable';

export interface AiModeOverrideSpec {
  key: string;
  type: AiModeOverrideType;
  values: string[];
  min: number | null;
  max: number | null;
  liveness: AiModeLiveness;
  /** The liveness as written, when this build does not know it. */
  rawLiveness?: string;
  /** `*`, `private`, or the mode ids it applies to. */
  modes: '*' | 'private' | string[];
  /** `consumer: "planned"`: accepted and stored, but nothing reads it yet, so it is not offered. */
  planned: boolean;
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
  value !== null && typeof value === 'object' && !Array.isArray(value);

const finite = (value: unknown): number | null => (typeof value === 'number' && Number.isFinite(value) ? value : null);

export function parseOverrideSpecs(contract: unknown): AiModeOverrideSpec[] {
  const overrides = isRecord(contract) && isRecord(contract.overrides) ? contract.overrides : {};
  const specs: AiModeOverrideSpec[] = [];
  for (const [key, raw] of Object.entries(overrides)) {
    if (!isRecord(raw)) continue;
    const type: AiModeOverrideType = raw.type === 'bool' || raw.type === 'int' || raw.type === 'enum' ? raw.type : 'unavailable';
    const values = Array.isArray(raw.values) ? raw.values.filter((v): v is string => typeof v === 'string') : [];
    const modes = raw.modes === '*' || raw.modes === 'private'
      ? raw.modes
      : Array.isArray(raw.modes)
        ? raw.modes.filter((m): m is string => typeof m === 'string')
        : [];
    const liveness = readLiveness(raw.liveness);
    specs.push({
      key,
      // An enum with nothing to choose from cannot be edited.
      type: type === 'enum' && values.length === 0 ? 'unavailable' : type,
      values,
      min: finite(raw.min),
      max: finite(raw.max),
      liveness,
      ...(liveness === 'unavailable' && typeof raw.liveness === 'string' && raw.liveness ? { rawLiveness: raw.liveness } : {}),
      modes,
      planned: raw.consumer === 'planned',
    });
  }
  return specs.sort((a, b) => (a.key < b.key ? -1 : a.key > b.key ? 1 : 0));
}

export function overrideAppliesTo(spec: AiModeOverrideSpec, mode: string): boolean {
  if (spec.modes === '*') return true;
  if (spec.modes === 'private') return isPrivateAiMode(mode);
  return spec.modes.includes(mode);
}

/** The settings the Advanced drawer offers for `mode`: those that apply to it and that something reads. */
export function shownOverrideSpecs(specs: readonly AiModeOverrideSpec[], mode: string): AiModeOverrideSpec[] {
  return specs.filter((spec) => !spec.planned && overrideAppliesTo(spec, mode));
}

/** Whether `value` is one the contract allows for this setting; the server checks again. */
export function isValidOverrideValue(spec: AiModeOverrideSpec, value: unknown): boolean {
  switch (spec.type) {
    case 'bool':
      return typeof value === 'boolean';
    case 'int':
      return (
        typeof value === 'number' &&
        Number.isInteger(value) &&
        (spec.min === null || value >= spec.min) &&
        (spec.max === null || value <= spec.max)
      );
    case 'enum':
      return typeof value === 'string' && spec.values.includes(value);
    default:
      return false;
  }
}

/**
 * The stored overrides to send with `mode`: those the contract does not apply to it are dropped.
 * A key this build's copy of the contract does not list is kept for the server to judge.
 */
export function overridesForMode(
  specs: readonly AiModeOverrideSpec[],
  mode: string,
  overrides: AiModeOverrides,
): AiModeOverrides {
  const out: AiModeOverrides = {};
  for (const [key, value] of Object.entries(overrides)) {
    const spec = specs.find((candidate) => candidate.key === key);
    if (!spec || (overrideAppliesTo(spec, mode) && isValidOverrideValue(spec, value))) out[key] = value;
  }
  return out;
}

/** The settings this build offers, from its copy of the contract (kept byte-identical by a test). */
export const AI_MODE_OVERRIDE_SPECS: readonly AiModeOverrideSpec[] = parseOverrideSpecs(contract);
