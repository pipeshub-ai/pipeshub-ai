/**
 * What choosing a mode would change, computed from the stored AI models
 * document alone, so the preview and the save compute the same thing. Pure:
 * no store, no network, no clock.
 */
import { canonicalDigest } from '../../libs/utils/canonical-json';
import { AI_MODEL_TYPES } from '../configuration_manager/constants/constants';
import { aiModelsDocDigest } from '../configuration_manager/services/aiModelsConfig.repository';
import type {
  AIModelConfiguration,
  AIModelsConfig,
} from '../configuration_manager/types/ai-models.types';
import {
  CONTRACT_VERSION,
  REPOINT,
  applicableOverrides,
  flattenPolicy,
  isAiMode,
  isPrivateMode,
  livenessOf,
  policyFor,
  PRIVATE_MODES,
  type AiMode,
  type Liveness,
  type Overrides,
} from './contract';
import { runsInsidePipesHub, sendsToLocalAddress } from './request-target';

export interface StoredAiMode {
  mode: AiMode;
  overrides: Overrides;
  contractVersion: number;
}

export interface AiModeDiff {
  roles: Array<{ role: string; from: string; to: string }>;
  defaults: Array<{ modelType: string; from: string; to: string }>;
  blocked: Array<{
    modelType: string;
    modelKey: string;
    name: string;
    reason: string;
  }>;
  policy: Array<{
    key: string;
    from: unknown;
    to: unknown;
    liveness: Liveness;
  }>;
  unresolved: Array<{
    modelType: string;
    role: string | null;
    modelKey: string;
    reason: string;
  }>;
}

export const CARD_REASONS = {
  noLocalLlm: 'NO_LOCAL_LLM',
  embeddingNotLocal: 'EMBEDDING_NOT_LOCAL',
  privateEndpointsBlocked: 'PRIVATE_ENDPOINTS_BLOCKED',
  belowDeploymentFloor: 'BELOW_DEPLOYMENT_FLOOR',
  llmHealthUnknown: 'LLM_HEALTH_UNKNOWN',
  settingsLocked: 'SETTINGS_LOCKED',
} as const;

const NOT_LOCAL = 'not_local';
const NO_LOCAL_MODEL = 'no_local_model';

/** Opaque name of the stored document: sha256 of its ciphertext, of "" when nothing is stored. */
export const docDigest = aiModelsDocDigest;

/**
 * Opaque name of a diff against one stored document under one contract version, for one requested mode and
 * overrides: two requests with the same diff but other overrides (one set to its mode's default) store different
 * settings, so they confirm with different hashes.
 */
export function diffHash(
  diff: AiModeDiff,
  digest: string,
  target: { mode: AiMode; overrides: Overrides },
  contractVersion: number = CONTRACT_VERSION,
): string {
  return canonicalDigest({
    contractVersion,
    diff,
    docDigest: digest,
    target: { mode: target.mode, overrides: target.overrides },
  });
}

/** The mode stored in the document, or null when none (or one this version cannot read) is stored. */
export function storedAiMode(
  doc: AIModelsConfig | null | undefined,
): StoredAiMode | null {
  const raw = (doc as { aiMode?: unknown } | null | undefined)?.aiMode as
    | { mode?: unknown; overrides?: unknown; contractVersion?: unknown }
    | undefined;
  if (!raw || typeof raw !== 'object' || !isAiMode(raw.mode)) return null;
  const overrides =
    raw.overrides &&
    typeof raw.overrides === 'object' &&
    !Array.isArray(raw.overrides)
      ? (raw.overrides as Overrides)
      : {};
  return {
    mode: raw.mode,
    overrides,
    contractVersion:
      typeof raw.contractVersion === 'number'
        ? raw.contractVersion
        : CONTRACT_VERSION,
  };
}

/**
 * The id of a stored mode this version cannot read (a later release's, or a damaged value), or null when the
 * stored mode is readable or none is stored. Such a mode is never read as cloud: the run pin applies the strictest
 * Private mode, the Python resolver refuses model calls, and a change over it names it in the preview.
 */
export function unreadableStoredMode(
  doc: AIModelsConfig | null | undefined,
): string | null {
  const raw = (doc as { aiMode?: unknown } | null | undefined)?.aiMode;
  if (raw === undefined || raw === null) return null;
  const mode =
    typeof raw === 'object' ? (raw as { mode?: unknown }).mode : undefined;
  if (isAiMode(mode)) return null;
  return typeof mode === 'string' && mode !== '' ? mode : 'unknown';
}

/** The strictest Private mode: what a stored mode this version cannot read is held to. */
export const STRICTEST_PRIVATE_MODE: AiMode = PRIVATE_MODES[0] as AiMode;

/** The policy row a change over an unreadable stored mode starts with, so the preview names what it replaces. */
export const MODE_POLICY_KEY = 'mode';

/**
 * Whether calls of `modelType` to this entry stay local: a model that runs inside PipesHub on a private server, whatever
 * its endpoint says, or one declared local whose provider sends requests to an address the admin set that names a
 * local host.
 */
export function entryIsLocal(
  modelType: string,
  entry: AIModelConfiguration | undefined | null,
): boolean {
  if (!entry) return false;
  if (runsInsidePipesHub(modelType, entry.provider, entry.configuration)) {
    return true;
  }
  return (
    entry.locality === 'local' &&
    sendsToLocalAddress(modelType, entry.provider, entry.configuration)
  );
}

/** A type's entries, skipping any that is not an object with a `modelKey`. */
export const bucketOf = (
  doc: AIModelsConfig | null | undefined,
  modelType: string,
): AIModelConfiguration[] => {
  const bucket = (doc as Record<string, unknown> | null | undefined)?.[
    modelType
  ];
  return Array.isArray(bucket)
    ? (bucket as unknown[]).filter(
        (entry): entry is AIModelConfiguration =>
          !!entry &&
          typeof entry === 'object' &&
          typeof (entry as { modelKey?: unknown }).modelKey === 'string',
      )
    : [];
};

/** The entry calls of this type go to: the one marked default, else the first. */
export function defaultEntry(
  doc: AIModelsConfig | null | undefined,
  modelType: string,
): AIModelConfiguration | undefined {
  const bucket = bucketOf(doc, modelType);
  return bucket.find((entry) => entry.isDefault) ?? bucket[0];
}

const firstLocal = (
  doc: AIModelsConfig | null | undefined,
  modelType: string,
): AIModelConfiguration | undefined =>
  bucketOf(doc, modelType)
    .filter((entry) => entryIsLocal(modelType, entry))
    .sort((a, b) =>
      a.modelKey < b.modelKey ? -1 : a.modelKey > b.modelKey ? 1 : 0,
    )[0];

const entryName = (entry: AIModelConfiguration): string => {
  const model = (entry.configuration as Record<string, unknown> | undefined)
    ?.model;
  const named =
    typeof model === 'string' ||
    typeof model === 'number' ||
    typeof model === 'boolean'
      ? String(model)
      : undefined;
  return entry.modelFriendlyName ?? named ?? entry.modelKey;
};

/** The role assignments that name a model type and key, by role name. */
export const roleEntries = (
  doc: AIModelsConfig | null | undefined,
): Array<[string, { modelType: string; modelKey: string }]> => {
  const roles = doc?.modelRoles;
  if (!roles || typeof roles !== 'object' || Array.isArray(roles)) return [];
  return Object.entries(roles as Record<string, unknown>)
    .filter(
      (pair): pair is [string, { modelType: string; modelKey: string }] => {
        const role = pair[1] as {
          modelType?: unknown;
          modelKey?: unknown;
        } | null;
        return (
          !!role &&
          typeof role.modelType === 'string' &&
          typeof role.modelKey === 'string'
        );
      },
    )
    .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0));
};

/** Why a Private mode cannot be chosen with this document, from the models alone. */
export function modelBlockers(
  doc: AIModelsConfig | null | undefined,
): string[] {
  const reasons: string[] = [];
  if (!firstLocal(doc, 'llm')) reasons.push(CARD_REASONS.noLocalLlm);
  const embedder = defaultEntry(doc, 'embedding');
  // No embedding entry means the built-in embedding service, which runs in this deployment.
  if (embedder && !entryIsLocal('embedding', embedder))
    reasons.push(CARD_REASONS.embeddingNotLocal);
  return reasons;
}

/**
 * The mode in force now, before any change: the stored one, replaced by the deployment floor when that is cloud.
 * A stored mode this version cannot read (`unreadable`) is held to the strictest Private mode whatever the floor,
 * as the run pin holds it, never cloud. The floor runs with no overrides, as the Python resolver runs it: a stored
 * cloud mode's overrides do not apply to it.
 */
export function currentMode(
  stored: StoredAiMode | null,
  floor: AiMode | null,
  unreadable: string | null = null,
): { mode: AiMode; overrides: Overrides } {
  if (stored && (isPrivateMode(stored.mode) || !floor)) {
    return { mode: stored.mode, overrides: stored.overrides };
  }
  if (!stored && unreadable !== null) {
    return { mode: STRICTEST_PRIVATE_MODE, overrides: {} };
  }
  return floor
    ? { mode: floor, overrides: {} }
    : { mode: 'cloud', overrides: stored?.overrides ?? {} };
}

function policyChanges(
  from: { mode: AiMode; overrides: Overrides },
  to: { mode: AiMode; overrides: Overrides },
): AiModeDiff['policy'] {
  const before = flattenPolicy(
    policyFor(from.mode, applicableOverrides(from.mode, from.overrides)),
  );
  const after = flattenPolicy(policyFor(to.mode, to.overrides));
  return Object.keys({ ...before, ...after })
    .sort()
    .filter((key) => JSON.stringify(before[key]) !== JSON.stringify(after[key]))
    .map((key) => ({
      key,
      from: before[key] ?? null,
      to: after[key] ?? null,
      liveness: livenessOf(key),
    }));
}

/**
 * What switching to `target` would change. Embedding is never moved. A
 * non-local default of a type Python can health-check moves to that type's
 * first local entry by `modelKey`; other types are listed as unresolved. No
 * entry is created or deleted, and switching to cloud moves nothing.
 */
export function computeDiff(
  doc: AIModelsConfig | null | undefined,
  current: { mode: AiMode; overrides: Overrides },
  target: { mode: AiMode; overrides: Overrides },
): AiModeDiff {
  const unreadable = unreadableStoredMode(doc);
  const diff: AiModeDiff = {
    roles: [],
    defaults: [],
    blocked: [],
    policy: [
      // A stored mode this version cannot read is replaced by the change: the preview says so by name.
      ...(unreadable !== null
        ? [
            {
              key: MODE_POLICY_KEY,
              from: unreadable,
              to: target.mode,
              liveness: 'live' as Liveness,
            },
          ]
        : []),
      ...policyChanges(current, target),
    ],
    unresolved: [],
  };
  if (!isPrivateMode(target.mode)) return diff;

  const targets = new Set(REPOINT.targets);
  const unresolvedOnly = new Set(REPOINT.unresolvedOnly);
  const neverMoved = new Set(REPOINT.neverMoved);
  // Where calls of each type go once the defaults have moved.
  const landing = new Map<string, AIModelConfiguration | undefined>();

  for (const modelType of AI_MODEL_TYPES) {
    for (const entry of bucketOf(doc, modelType)) {
      if (!entryIsLocal(modelType, entry)) {
        diff.blocked.push({
          modelType,
          modelKey: entry.modelKey,
          name: entryName(entry),
          reason: NOT_LOCAL,
        });
      }
    }
    const current = defaultEntry(doc, modelType);
    if (
      !current ||
      entryIsLocal(modelType, current) ||
      neverMoved.has(modelType)
    ) {
      landing.set(modelType, current);
      continue;
    }
    if (targets.has(modelType)) {
      const to = firstLocal(doc, modelType);
      landing.set(modelType, to);
      if (to) {
        diff.defaults.push({
          modelType,
          from: current.modelKey,
          to: to.modelKey,
        });
      } else if (modelType !== 'llm') {
        // A Private card without a local llm is blocked before any diff is used.
        diff.unresolved.push({
          modelType,
          role: null,
          modelKey: current.modelKey,
          reason: NO_LOCAL_MODEL,
        });
      }
    } else if (unresolvedOnly.has(modelType)) {
      landing.set(modelType, current);
      diff.unresolved.push({
        modelType,
        role: null,
        modelKey: current.modelKey,
        reason: NOT_LOCAL,
      });
    }
  }

  for (const [role, { modelType, modelKey }] of roleEntries(doc)) {
    const assigned = bucketOf(doc, modelType).find(
      (entry) => entry.modelKey === modelKey,
    );
    // A role on a missing entry already falls back to its type's default.
    if (!assigned || entryIsLocal(modelType, assigned)) continue;
    if (targets.has(modelType)) {
      const landed = landing.get(modelType);
      const to =
        landed && entryIsLocal(modelType, landed)
          ? landed
          : firstLocal(doc, modelType);
      if (to) diff.roles.push({ role, from: modelKey, to: to.modelKey });
      else
        diff.unresolved.push({
          modelType,
          role,
          modelKey,
          reason: NO_LOCAL_MODEL,
        });
    } else {
      diff.unresolved.push({ modelType, role, modelKey, reason: NOT_LOCAL });
    }
  }
  return diff;
}

/** Apply a diff's re-points to `doc` in place. */
export function applyRepoints(doc: AIModelsConfig, diff: AiModeDiff): void {
  for (const { modelType, to } of diff.defaults) {
    for (const entry of bucketOf(doc, modelType))
      entry.isDefault = entry.modelKey === to;
  }
  const roles = doc.modelRoles ?? {};
  for (const { role, to } of diff.roles) {
    const assignment = roles[role];
    if (assignment) assignment.modelKey = to;
  }
  doc.modelRoles = roles;
}

/** Whether the document has a role or default on a model that is not local. */
export function hasNonLocalSelection(
  doc: AIModelsConfig | null | undefined,
): boolean {
  for (const modelType of AI_MODEL_TYPES) {
    const current = defaultEntry(doc, modelType);
    if (current && !entryIsLocal(modelType, current)) return true;
  }
  return roleEntries(doc).some(([, { modelType, modelKey }]) => {
    const assigned = bucketOf(doc, modelType).find(
      (entry) => entry.modelKey === modelKey,
    );
    return !!assigned && !entryIsLocal(modelType, assigned);
  });
}
