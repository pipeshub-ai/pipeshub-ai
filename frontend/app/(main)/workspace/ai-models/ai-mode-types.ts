// Types and readers for the AI mode API (`/api/v1/configurationManager/ai-mode`).
// The server documents card states, reasons, sources, error codes and progress steps as
// extensible: a value this build does not know reads as "unavailable", never as a choice.

export const AI_MODE_IDS = ['cloud', 'cpu', 'gpu_small', 'gpu_large'] as const;
export type KnownAiModeId = (typeof AI_MODE_IDS)[number];
export const PRIVATE_AI_MODE_IDS: readonly KnownAiModeId[] = ['cpu', 'gpu_small', 'gpu_large'];

export const AI_MODE_CARD_STATES = ['hidden', 'unknown', 'locked', 'blocked', 'available', 'current'] as const;
/** `unavailable` stands for any state the server sent that this build does not know. */
export type AiModeCardState = (typeof AI_MODE_CARD_STATES)[number] | 'unavailable';

export const AI_MODE_SOURCES = ['stored', 'env', 'default', 'lkg'] as const;
export type AiModeSource = (typeof AI_MODE_SOURCES)[number] | 'unavailable';

export const AI_MODE_REASONS = [
  'NO_LOCAL_LLM',
  'LLM_HEALTH_UNKNOWN',
  'EMBEDDING_NOT_LOCAL',
  'CAPS_TOO_LOW',
  'SETTINGS_LOCKED',
  'PRIVATE_ENDPOINTS_BLOCKED',
  'BELOW_DEPLOYMENT_FLOOR',
] as const;
export type KnownAiModeReason = (typeof AI_MODE_REASONS)[number];

export const AI_MODE_ERROR_CODES = [
  'AI_MODE_NOT_AVAILABLE',
  'AI_MODE_CONTRACT_MISMATCH',
  'AI_MODE_BELOW_DEPLOYMENT_FLOOR',
  'AI_MODE_CARD_BLOCKED',
  'AI_MODE_SETTINGS_LOCKED',
  'AI_MODE_DIFF_CHANGED',
  'HEALTH_CHECK_FAILED',
  'LOCALITY_NOT_PRIVATE',
  'AI_MODE_SAVE_FAILED',
  'AI_MODE_PUBLISH_FAILED',
] as const;
export type KnownAiModeErrorCode = (typeof AI_MODE_ERROR_CODES)[number];

export const AI_MODE_STEPS = ['validating', 'health_check', 'saving', 'publishing'] as const;
export type AiModeStep = (typeof AI_MODE_STEPS)[number] | 'unavailable';

export const AI_MODE_LIVENESS = ['live', 'live_per_record', 'restart', 'reindex'] as const;
export type AiModeLiveness = (typeof AI_MODE_LIVENESS)[number] | 'unavailable';

export type AiModeOverrides = Record<string, unknown>;

export interface AiModeCard {
  state: AiModeCardState;
  /** The state as sent, when this build does not know it. */
  rawState?: string;
  /** Reason codes as sent; unknown ones are worded generically. */
  reasons: string[];
}

export interface AiModeStatus {
  stored: { mode: string; overrides: AiModeOverrides; contractVersion: number } | null;
  effective: {
    mode: string;
    source: AiModeSource;
    /** The source as sent, when this build does not know it. */
    rawSource?: string;
    degraded: boolean;
    clampedFrom: string | null;
  };
  deploymentFloor: string | null;
  privateModesAvailable: boolean;
  contractVersion: number;
  /** Cards in display order: the known modes first, then any the server added. */
  cards: Array<{ mode: string } & AiModeCard>;
  custom: boolean;
  /** Opaque name of the settings document this answer was read from, as a preview names it; absent from older servers. */
  docDigest?: string;
}

export interface AiModeDiff {
  roles: Array<{ role: string; from: string | null; to: string | null }>;
  defaults: Array<{ modelType: string; from: string | null; to: string | null }>;
  blocked: Array<{ modelType: string; modelKey: string; name: string; reason: string }>;
  /** `key` is a policy path (`retrieval.keepMax`); `rawLiveness` is set when this build does not know the liveness. */
  policy: Array<{ key: string; from: unknown; to: unknown; liveness: AiModeLiveness; rawLiveness?: string }>;
  /** A default that has no local model to move to; `role` is null for a model type's own default. */
  unresolved: Array<{ modelType: string; role: string | null; modelKey: string | null }>;
}

export interface AiModePreview {
  diff: AiModeDiff;
  /** Opaque: sent back as `confirmDiffHash`, never parsed. */
  diffHash: string;
  docDigest: string;
}

export interface AiModeRequest {
  mode: string;
  overrides: AiModeOverrides;
  contractVersion: number;
}

/** A refusal before or during the job: a known code, or `unavailable` with the server's words. */
export interface AiModeRefusal {
  code: KnownAiModeErrorCode | 'unavailable';
  /** The code exactly as sent, when there was one. */
  rawCode?: string;
  /** The server's sentence when it was written for a person; null otherwise. */
  message: string | null;
  reasons: string[];
  /** The model a failed health check names, by name or by key. */
  model?: string;
  modelKey?: string;
  status?: number;
}

export interface AiModeProgress {
  step: AiModeStep;
  rawStep?: string;
  message: string | null;
}

export type AiModeApplyOutcome =
  | { kind: 'done'; changed: boolean; mode: string | null; reconciled: boolean }
  | { kind: 'refused'; refusal: AiModeRefusal }
  /**
   * The stream ended without `done` or `error`, so the change may or may not have been saved:
   * `idle` when nothing arrived for the watchdog's time and the client closed it, else `dropped`.
   */
  | { kind: 'interrupted'; cause: 'idle' | 'dropped'; message: string | null };

const isRecord = (value: unknown): value is Record<string, unknown> =>
  value !== null && typeof value === 'object' && !Array.isArray(value);

const str = (value: unknown): string | null => (typeof value === 'string' && value.trim() ? value : null);

function oneOf<T extends string>(known: readonly T[], value: unknown): T | null {
  return typeof value === 'string' && (known as readonly string[]).includes(value) ? (value as T) : null;
}

export function isKnownAiMode(mode: string): mode is KnownAiModeId {
  return (AI_MODE_IDS as readonly string[]).includes(mode);
}

export function isPrivateAiMode(mode: string): boolean {
  return (PRIVATE_AI_MODE_IDS as readonly string[]).includes(mode);
}

export function readCardState(value: unknown): AiModeCardState {
  return oneOf(AI_MODE_CARD_STATES, value) ?? 'unavailable';
}

export function readLiveness(value: unknown): AiModeLiveness {
  return oneOf(AI_MODE_LIVENESS, value) ?? 'unavailable';
}

export function readStep(value: unknown): AiModeStep {
  return oneOf(AI_MODE_STEPS, value) ?? 'unavailable';
}

export function isKnownReason(code: string): code is KnownAiModeReason {
  return (AI_MODE_REASONS as readonly string[]).includes(code);
}

function stringList(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string' && item.length > 0) : [];
}

function versionOf(value: unknown): number {
  return typeof value === 'number' && Number.isInteger(value) && value > 0 ? value : 0;
}

/**
 * Reads `GET /ai-mode`. Anything missing or malformed reads the cautious way: Private cards
 * are shown only when the server says `privateModesAvailable: true`, an unknown card state
 * cannot be chosen, and an unknown source says so rather than claiming one.
 */
export function readAiModeStatus(raw: unknown): AiModeStatus {
  const body = isRecord(raw) ? raw : {};
  const stored = isRecord(body.stored) && str(body.stored.mode)
    ? {
        mode: body.stored.mode as string,
        overrides: isRecord(body.stored.overrides) ? body.stored.overrides : {},
        contractVersion: versionOf(body.stored.contractVersion),
      }
    : null;
  const effectiveRaw = isRecord(body.effective) ? body.effective : {};
  const effectiveMode = str(effectiveRaw.mode) ?? stored?.mode ?? 'unavailable';
  const cardsRaw = isRecord(body.cards) ? body.cards : {};
  const ordered = [
    ...AI_MODE_IDS.filter((mode) => mode in cardsRaw),
    ...Object.keys(cardsRaw).filter((mode) => !isKnownAiMode(mode)).sort(),
  ];
  const cards = ordered.map((mode) => {
    const card = isRecord(cardsRaw[mode]) ? (cardsRaw[mode] as Record<string, unknown>) : {};
    // A mode this build has no words for cannot be chosen from here.
    const state = isKnownAiMode(mode) ? readCardState(card.state) : 'unavailable';
    const rawState = state === 'unavailable' ? str(card.state) : null;
    return { mode, state, ...(rawState ? { rawState } : {}), reasons: stringList(card.reasons) };
  });
  const source = oneOf(AI_MODE_SOURCES, effectiveRaw.source) ?? 'unavailable';
  const rawSource = source === 'unavailable' ? str(effectiveRaw.source) : null;
  return {
    stored,
    effective: {
      mode: effectiveMode,
      source,
      ...(rawSource ? { rawSource } : {}),
      degraded: effectiveRaw.degraded === true,
      clampedFrom: str(effectiveRaw.clampedFrom),
    },
    deploymentFloor: str(body.deploymentFloor),
    privateModesAvailable: body.privateModesAvailable === true,
    contractVersion: versionOf(body.contractVersion),
    cards,
    custom: body.custom === true,
    ...(str(body.docDigest) ? { docDigest: str(body.docDigest) } : {}),
  };
}

function nullableString(value: unknown): string | null {
  return typeof value === 'string' && value ? value : null;
}

/** Reads `POST /ai-mode/preview`. A response without a hash cannot be confirmed, so it is refused. */
export function readAiModePreview(raw: unknown): AiModePreview | null {
  if (!isRecord(raw)) return null;
  const diffHash = str(raw.diffHash);
  if (!diffHash) return null;
  const diff = isRecord(raw.diff) ? raw.diff : {};
  const list = (value: unknown) => (Array.isArray(value) ? value.filter(isRecord) : []);
  return {
    diffHash,
    docDigest: str(raw.docDigest) ?? '',
    diff: {
      roles: list(diff.roles).map((row) => ({
        role: String(row.role ?? ''),
        from: nullableString(row.from),
        to: nullableString(row.to),
      })),
      defaults: list(diff.defaults).map((row) => ({
        modelType: String(row.modelType ?? ''),
        from: nullableString(row.from),
        to: nullableString(row.to),
      })),
      blocked: list(diff.blocked).map((row) => ({
        modelType: String(row.modelType ?? ''),
        modelKey: String(row.modelKey ?? ''),
        name: String(row.name ?? row.modelKey ?? ''),
        reason: String(row.reason ?? ''),
      })),
      policy: list(diff.policy).map((row) => {
        const liveness = readLiveness(row.liveness);
        const rawLiveness = liveness === 'unavailable' ? str(row.liveness) : null;
        return {
          key: String(row.key ?? ''),
          from: row.from,
          to: row.to,
          liveness,
          ...(rawLiveness ? { rawLiveness } : {}),
        };
      }),
      unresolved: list(diff.unresolved).map((row) => ({
        modelType: String(row.modelType ?? ''),
        role: nullableString(row.role),
        modelKey: nullableString(row.modelKey),
      })),
    },
  };
}

export function isAiModeDiffEmpty(diff: AiModeDiff): boolean {
  return (
    diff.roles.length === 0 &&
    diff.defaults.length === 0 &&
    diff.blocked.length === 0 &&
    diff.policy.length === 0 &&
    diff.unresolved.length === 0
  );
}

/** The domain code of a refusal body: `{code}` or the error middleware's `{error: {code, details}}`. */
export function aiModeCodeOf(body: unknown): string | undefined {
  if (!isRecord(body)) return undefined;
  const nested = isRecord(body.error) ? body.error : {};
  const nestedDetails = isRecord(nested.details) ? nested.details : {};
  const details = isRecord(body.details) ? body.details : {};
  // `HTTP_CONFLICT` and the like name the status class, not the reason.
  const candidates = [body.code, nested.code, nestedDetails.code, details.code];
  for (const candidate of candidates) {
    if (typeof candidate === 'string' && candidate && !candidate.startsWith('HTTP_')) return candidate;
  }
  return undefined;
}

function reasonsOf(body: unknown): string[] {
  if (!isRecord(body)) return [];
  const nested = isRecord(body.error) ? body.error : {};
  const nestedDetails = isRecord(nested.details) ? nested.details : {};
  const details = isRecord(body.details) ? body.details : {};
  for (const value of [body.reasons, nested.reasons, nestedDetails.reasons, details.reasons]) {
    const list = stringList(value);
    if (list.length > 0) return list;
  }
  return [];
}

function modelOf(body: unknown): string | undefined {
  if (!isRecord(body)) return undefined;
  const nested = isRecord(body.error) ? body.error : {};
  const nestedDetails = isRecord(nested.details) ? nested.details : {};
  return str(body.model) ?? str(nestedDetails.model) ?? undefined;
}

function modelKeyOf(body: unknown): string | undefined {
  if (!isRecord(body)) return undefined;
  const nested = isRecord(body.error) ? body.error : {};
  const nestedDetails = isRecord(nested.details) ? nested.details : {};
  return str(body.modelKey) ?? str(nestedDetails.modelKey) ?? undefined;
}

/**
 * A refusal from a JSON body (pre-stream 4xx, preview 4xx) or an SSE `error` event's data.
 * `readableMessage` is the caller's judgement of whether the server's text is fit to show.
 */
export function readAiModeRefusal(
  body: unknown,
  readableMessage: string | null,
  status?: number,
): AiModeRefusal {
  const rawCode = aiModeCodeOf(body);
  const code = oneOf(AI_MODE_ERROR_CODES, rawCode) ?? 'unavailable';
  const model = modelOf(body);
  const modelKey = modelKeyOf(body);
  return {
    code,
    ...(rawCode ? { rawCode } : {}),
    message: readableMessage,
    reasons: reasonsOf(body),
    ...(model ? { model } : {}),
    ...(modelKey ? { modelKey } : {}),
    ...(status !== undefined ? { status } : {}),
  };
}
