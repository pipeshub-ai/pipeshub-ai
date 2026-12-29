import { apiClient } from '@/lib/api';

const BASE = '/api/v1/configurationManager/platform';
const SETTINGS_URL = `${BASE}/settings`;
const AVAILABLE_FLAGS_URL = `${BASE}/feature-flags/available`;

const BYTES_PER_MB = 1024 * 1024;

/** The largest upload limit the settings API takes (1 GB). */
export const MAX_FILE_SIZE_LIMIT_MB = 1024;

// ========================================
// Types
// ========================================

/** The admin's answer to the one-time notice about durable agent chat (UX1). */
export type DurableDefaultChoice = 'adopted' | 'kept' | 'dismissed';
export type DurableDefaultNotice = 'pending' | DurableDefaultChoice;

/** The switches of one janitor task, as the settings endpoint shows them. */
export interface TaskSwitches {
  enabled?: boolean;
  dryRun?: boolean;
}

/**
 * The retention windows and janitor task switches as the settings endpoint shows them, defaults filled in. A save
 * replaces the stored value as a whole, so an edit sends back all of it (whatever else is in it) with its own fields
 * changed.
 */
export interface DataRetentionPayload {
  chatRetentionDays?: number;
  tasks?: Record<string, TaskSwitches>;
  [key: string]: unknown;
}

/** Shape returned by the settings endpoint */
export interface PlatformSettingsPayload {
  fileUploadMaxSizeBytes: number;
  /** Every flag's effective value. */
  featureFlags: Record<string, boolean>;
  /** Only the flags an admin changed; the rest follow their release default. */
  featureFlagOverrides?: Record<string, boolean>;
  notices?: { durableAgentDefault?: DurableDefaultNotice };
  /** English language name agents answer in; '' leaves agents to their own prompt. Absent on older servers. */
  responseLanguage?: string;
  /** Absent on older servers. */
  dataRetention?: DataRetentionPayload;
  /** False when this account may not change the retention settings; absent means it may (so an older server, or one that does not limit it, leaves it editable). */
  dataRetentionEditable?: boolean;
}

/** What a save sends: only what changed. A flag set to its release default follows that default again. */
export interface PlatformSettingsChanges {
  fileUploadMaxSizeBytes?: number;
  featureFlags?: Record<string, boolean>;
  notices?: { durableAgentDefault: DurableDefaultChoice };
  /** '' clears the language. */
  responseLanguage?: string;
  /** The whole value, never a part of it: a save replaces what is stored (see DataRetentionPayload). */
  dataRetention?: DataRetentionPayload;
  /** What the page showed for each setting sent (UX2): the server refuses a save over someone else's newer choice. */
  expected?: { featureFlags?: Record<string, boolean>; fileUploadMaxSizeBytes?: number; responseLanguage?: string };
}

/** The server's reason code when someone else changed a setting this save decides (UX2). */
export const LABS_CHANGED = 'labs_changed';

/** A save refused because another admin changed what it decides since the page loaded. */
export function isLabsChanged(error: unknown): boolean {
  const failure = error as {
    statusCode?: number;
    originalError?: { response?: { data?: { error?: { reasonCode?: unknown } } } };
  } | null;
  return (
    failure?.statusCode === 409 &&
    failure.originalError?.response?.data?.error?.reasonCode === LABS_CHANGED
  );
}

/** A single available feature flag descriptor */
export interface AvailableFlag {
  key: string;
  label: string;
  description: string;
  /** Translation key of the description, shown instead of it; its text can include `{{description}}`. */
  descriptionKey?: string;
  defaultEnabled: boolean;
  /** Labs shows these only after "Show advanced feature flags" is opened. */
  advanced?: boolean;
  /** A switch of the agent harness, which is in beta; listed only where the install turned the harness on. */
  requiresAgentHarness?: boolean;
  /** A feature in beta, whatever it needs (Scheduled runs, ADR-SCH-02): Labs marks it Beta. */
  beta?: boolean;
  /** Why this install cannot serve the feature; its switch is off and locked. */
  unavailableReason?: string;
}

export interface AvailableFlagsResponse {
  flags: AvailableFlag[];
}

/** Something the server says about a save it kept, such as a part it could not finish; `message` is written for the admin. */
export interface SaveWarning {
  code: string;
  message: string;
}

// ========================================
// Helpers
// ========================================

export const bytesToMb = (bytes: number): number => Math.round(bytes / BYTES_PER_MB);
export const mbToBytes = (mb: number): number => mb * BYTES_PER_MB;

/** The warnings in a save's response: none when the field is missing or not a list, and entries without a code or message are skipped. */
export function readSaveWarnings(body: unknown): SaveWarning[] {
  const warnings: unknown = (body as { warnings?: unknown } | null | undefined)?.warnings;
  if (!Array.isArray(warnings)) return [];
  return warnings.filter(
    (warning): warning is SaveWarning =>
      typeof warning?.code === 'string' && typeof warning.message === 'string' && warning.message !== '',
  );
}

// ========================================
// API
// ========================================

export const LabsApi = {
  /** GET /platform/settings — returns raw bytes */
  async getSettings(): Promise<PlatformSettingsPayload> {
    const { data } = await apiClient.get<PlatformSettingsPayload>(SETTINGS_URL);
    return data;
  },

  /** POST /platform/settings — records only what is sent. `replaceUnreadable` overwrites settings that cannot be read. */
  async saveSettings(changes: PlatformSettingsChanges, replaceUnreadable = false): Promise<SaveWarning[]> {
    const body = replaceUnreadable ? { ...changes, replaceUnreadable: true } : changes;
    const response = await apiClient.post(SETTINGS_URL, body, { suppressErrorToast: true });
    return readSaveWarnings(response?.data);
  },

  /** GET /platform/feature-flags/available — list of toggleable flags */
  async getAvailableFlags(): Promise<AvailableFlag[]> {
    const { data } = await apiClient.get<AvailableFlagsResponse>(AVAILABLE_FLAGS_URL);
    return Array.isArray(data?.flags) ? data.flags : [];
  },
};
