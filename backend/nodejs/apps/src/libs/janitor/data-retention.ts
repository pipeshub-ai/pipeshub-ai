/**
 * `dataRetention` in the platform settings: how long each kind of leftover data is kept, and per-task switches for the
 * janitor. The defaults and bounds are the same as Python's `app/services/janitor/settings.py`; a Python unit test parses
 * this file and compares, so keep `DATA_RETENTION_DEFAULTS` and `DATA_RETENTION_BOUNDS` as flat object literals.
 */

export const HOUR_MS = 3600_000;
export const DAY_MS = 24 * HOUR_MS;

export const DATA_RETENTION_DEFAULTS = {
  softDeleteGraceDays: 30,
  userActivitiesDays: 180,
  mailLogDays: 90,
  docstoreChangesDays: 14,
  expiredAuthArtifactsDays: 30,
  abandonedUploadHours: 24,
  feedbackAttachmentDays: 90,
  fileVersionsKeep: 10,
  orphanGraphNodeMinAgeDays: 7,
  tempDirMaxAgeHours: 24,
  skillCandidateMaxAgeDays: 90,
  chatRetentionDays: 365,
} as const;

export type DataRetentionKey = keyof typeof DATA_RETENTION_DEFAULTS;

// Floors keep a typo from emptying a store: userActivitiesDays stays above the 30-day refresh token lifetime,
// docstoreChangesDays above a rollback follower's window.
export const DATA_RETENTION_BOUNDS: Readonly<
  Record<DataRetentionKey, readonly [number, number]>
> = {
  softDeleteGraceDays: [1, 3650],
  userActivitiesDays: [31, 3650],
  mailLogDays: [1, 3650],
  docstoreChangesDays: [7, 3650],
  expiredAuthArtifactsDays: [1, 3650],
  abandonedUploadHours: [1, 8760],
  feedbackAttachmentDays: [1, 3650],
  fileVersionsKeep: [1, 1000],
  orphanGraphNodeMinAgeDays: [1, 365],
  tempDirMaxAgeHours: [1, 720],
  skillCandidateMaxAgeDays: [1, 3650],
  // Live chats are deleted only once the chatRetention task is turned on; a week is the shortest window.
  chatRetentionDays: [7, 3650],
};

export const DATA_RETENTION_KEYS = Object.keys(
  DATA_RETENTION_DEFAULTS,
) as DataRetentionKey[];

/** Keys that hold a count, not an age. */
export const DATA_RETENTION_COUNT_KEYS: readonly DataRetentionKey[] = [
  'fileVersionsKeep',
];

/** A janitor task name: camelCase, unique across the Python and Node services. */
export const JANITOR_TASK_NAME = /^[a-z][A-Za-z0-9]{1,63}$/;

/** Tasks the Python connectors service runs; the status endpoint lists them when the store cannot list keys. */
export const PYTHON_JANITOR_TASKS: readonly string[] = [
  'heartbeat',
  'customSourceWatch',
  'pushOrphans',
  'chatAbandonedUploads',
  'chatCancelledUploads',
  'agentPurge',
  'projectPurge',
  'skillOrphans',
  'toolsetCredentialOrphans',
  'artifactOrphans',
  'conversationRecordRedaction',
  'tempDirs',
  'connectorCacheOrphans',
  'kbAbandonedUploads',
  'customSourceCleanup',
  'streamGroups',
  'orgRedisKeys',
  'customSourceRemoval',
  'crmOrphans',
  'orphanGraphNodes',
  'ungrantedPerUserRecords',
  'orphanVectorPoints',
  'danglingGraphEdges',
  'orphanCodeBlocks',
];

/** The shared tasks the Node service runs (`ossJanitorTasks`), unavailable ones included. */
export const NODE_JANITOR_TASKS: readonly string[] = [
  'ttlSweep',
  'retentionSweep',
  'nodeHeartbeat',
  'conversationPurge',
  'conversationDeletedAtBackfill',
  'legacyConversationDrop',
  'temporaryChatSweep',
  'chatRetention',
  'interruptedChats',
  'projectFileAccess',
  'fileVersions',
  'userActivities',
  'mailLog',
  'oauthApps',
  'userPurge',
  'groupPurge',
  'orgPurge',
  'citationChecks',
  'citationBackfill',
];

const editionTaskNames = new Set<string>();

/** Names of the tasks an edition adds, in either service, so their switches can be saved. */
export function registerJanitorTaskNames(names: readonly string[]): void {
  for (const name of names) editionTaskNames.add(name);
}

/** Whether `dataRetention.tasks` may hold switches for `name`: a task of either service, shared or the edition's. */
export function isKnownJanitorTask(name: string): boolean {
  return (
    PYTHON_JANITOR_TASKS.includes(name) ||
    NODE_JANITOR_TASKS.includes(name) ||
    editionTaskNames.has(name)
  );
}

export interface JanitorTaskSwitches {
  enabled?: boolean;
  dryRun?: boolean;
  /** For a purge task: also take items deleted before the task first ran. */
  includePreexisting?: boolean;
  /** orphanGraphNodes only: also remove stub users written before stubs were marked. */
  legacyStubUsers?: boolean;
}

/** As stored and as sent: every key optional, missing means default. */
export type DataRetention = Partial<Record<DataRetentionKey, number>> & {
  tasks?: Record<string, JanitorTaskSwitches>;
};

/** Every shared key with its default filled in; keys an edition adds are passed through. */
export type DataRetentionDisplay = Record<DataRetentionKey, number> & {
  tasks: Record<string, JanitorTaskSwitches>;
  [key: string]: unknown;
};

/** As the janitor reads it: ages in milliseconds with env overrides applied, counts as counts. */
export interface ResolvedRetention {
  ms: Record<string, number>;
  counts: Record<string, number>;
  tasks: Record<string, JanitorTaskSwitches>;
  /** Keys this build does not know, kept for tasks an edition adds. */
  extra: Record<string, unknown>;
  env: NodeJS.ProcessEnv;
}

type Env = NodeJS.ProcessEnv | Record<string, string | undefined>;

/** `userActivities` -> `USER_ACTIVITIES`. */
export function upperSnake(name: string): string {
  return name.replace(/(?<=[a-z0-9])(?=[A-Z])/g, '_').toUpperCase();
}

/** `tempDirMaxAgeHours` -> `DATA_RETENTION_TEMP_DIR_MAX_AGE_SECONDS`. */
export function overrideEnvName(key: string): string {
  return `DATA_RETENTION_${upperSnake(key.replace(/(Days|Hours)$/, ''))}_SECONDS`;
}

export function envSeconds(
  name: string,
  env: Env = process.env,
): number | null {
  const raw = env[name];
  if (raw === undefined || raw.trim() === '') return null;
  const n = Number(raw);
  return Number.isFinite(n) ? Math.max(0, n) : null;
}

export function envBool(name: string, env: Env = process.env): boolean | null {
  const raw = (env[name] ?? '').trim().toLowerCase();
  if (['true', '1', 'yes'].includes(raw)) return true;
  if (['false', '0', 'no'].includes(raw)) return false;
  return null;
}

/** A stored value clamped to its bounds; anything that is not a whole number reads as the default. */
export function boundedInt(
  raw: unknown,
  fallback: number,
  low: number,
  high: number,
): number {
  let n: number;
  if (typeof raw === 'number') n = raw;
  else if (typeof raw === 'string' && /^\s*[+-]?\d+\s*$/.test(raw))
    n = Number(raw);
  else return fallback;
  if (!Number.isInteger(n)) return fallback;
  return Math.min(high, Math.max(low, n));
}

function unitMs(key: string): number {
  if (key.endsWith('Days')) return DAY_MS;
  if (key.endsWith('Hours')) return HOUR_MS;
  throw new Error(`not an age key: ${key}`);
}

const EXTRA_AGE_KEYS = new Map<string, [number, number, number]>();

/** Lets `retentionMs` resolve an age key that is not one of the shared ones (`...Days` or `...Hours`). */
export function registerAgeKey(
  key: string,
  bounds: { default: number; low: number; high: number },
): void {
  if (key in DATA_RETENTION_DEFAULTS || !/(Days|Hours)$/.test(key))
    throw new Error(`not an extra age key: ${key}`);
  EXTRA_AGE_KEYS.set(key, [bounds.default, bounds.low, bounds.high]);
}

function ageMs(
  key: string,
  raw: unknown,
  fallback: number,
  low: number,
  high: number,
  env: Env,
): number {
  // The override bypasses the floor on purpose: it is how a test shortens a window to seconds.
  const seconds = envSeconds(overrideEnvName(key), env);
  if (seconds !== null) return Math.trunc(seconds * 1000);
  return boundedInt(raw, fallback, low, high) * unitMs(key);
}

const asObject = (raw: unknown): Record<string, unknown> =>
  raw !== null && typeof raw === 'object' && !Array.isArray(raw)
    ? (raw as Record<string, unknown>)
    : {};

function readTasks(raw: unknown): Record<string, JanitorTaskSwitches> {
  const tasks: Record<string, JanitorTaskSwitches> = {};
  for (const [name, value] of Object.entries(asObject(raw))) {
    const switches = asObject(value);
    const out: JanitorTaskSwitches = {};
    if (typeof switches.enabled === 'boolean') out.enabled = switches.enabled;
    if (typeof switches.dryRun === 'boolean') out.dryRun = switches.dryRun;
    if (typeof switches.includePreexisting === 'boolean')
      out.includePreexisting = switches.includePreexisting;
    if (typeof switches.legacyStubUsers === 'boolean')
      out.legacyStubUsers = switches.legacyStubUsers;
    tasks[name] = out;
  }
  return tasks;
}

/** The stored `dataRetention` (anything) as the janitor uses it. */
export function resolveDataRetention(
  raw: unknown,
  env: Env = process.env,
): ResolvedRetention {
  const stored = asObject(raw);
  const ms: Record<string, number> = {};
  const counts: Record<string, number> = {};
  for (const key of DATA_RETENTION_KEYS) {
    const [low, high] = DATA_RETENTION_BOUNDS[key];
    const fallback = DATA_RETENTION_DEFAULTS[key];
    if (DATA_RETENTION_COUNT_KEYS.includes(key))
      counts[key] = boundedInt(stored[key], fallback, low, high);
    else ms[key] = ageMs(key, stored[key], fallback, low, high, env);
  }
  const extra = Object.fromEntries(
    Object.entries(stored).filter(
      ([key]) => !(key in DATA_RETENTION_DEFAULTS) && key !== 'tasks',
    ),
  );
  return {
    ms,
    counts,
    tasks: readTasks(stored.tasks),
    extra,
    env: env,
  };
}

/** The window for `key` in ms; throws for a key nobody declared, so a typo fails the task instead of reading 0. */
export function retentionMs(settings: ResolvedRetention, key: string): number {
  const known = settings.ms[key];
  if (known !== undefined) return known;
  const extra = EXTRA_AGE_KEYS.get(key);
  if (extra === undefined) throw new Error(`unknown dataRetention key: ${key}`);
  const [fallback, low, high] = extra;
  return ageMs(key, settings.extra[key], fallback, low, high, settings.env);
}

/** Whether a task runs and whether it only reports: stored switch, else the task's default; `JANITOR_<TASK>_DRY_RUN` wins. */
export function taskSwitches(
  settings: ResolvedRetention,
  name: string,
  defaults: { enabled: boolean; dryRun: boolean },
): { enabled: boolean; dryRun: boolean } {
  const stored = settings.tasks[name] ?? {};
  const forced = envBool(`JANITOR_${upperSnake(name)}_DRY_RUN`, settings.env);
  return {
    enabled: stored.enabled ?? defaults.enabled,
    dryRun: forced ?? stored.dryRun ?? defaults.dryRun,
  };
}

/** What the settings page shows: the stored values with defaults filled in, no env overrides. */
export function resolveDataRetentionForDisplay(
  raw: unknown,
): DataRetentionDisplay {
  const stored = asObject(raw);
  const out: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(stored)) {
    if (!(key in DATA_RETENTION_DEFAULTS) && key !== 'tasks') out[key] = value;
  }
  for (const key of DATA_RETENTION_KEYS) {
    const [low, high] = DATA_RETENTION_BOUNDS[key];
    out[key] = boundedInt(stored[key], DATA_RETENTION_DEFAULTS[key], low, high);
  }
  out.tasks = readTasks(stored.tasks);
  return out as DataRetentionDisplay;
}
