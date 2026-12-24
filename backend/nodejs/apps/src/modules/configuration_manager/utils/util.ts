import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { configPaths } from '../paths/paths';
import {
  PLATFORM_FEATURE_FLAGS,
  PlatformFeatureFlagDef,
} from '../constants/constants';
import { KB_UPLOAD_LIMITS } from '../../knowledge_base/constants/kb.constants';
import { decodeStored, updateConfig } from '../../../libs/secrets/updateConfig';
import { configCipher } from '../../../libs/secrets/configCipher';
import { EDITION_PLATFORM_FEATURE_FLAGS } from '../../../edition';
import { Logger } from '../../../libs/services/logger.service';
import {
  applyFlagChanges,
  effectiveFlags,
  FEATURE_FLAGS_VERSION,
  FlagChanges,
  PlatformNotices,
  readFlagState,
} from './flag-overrides';
import { GENERATION_KEY, nextGeneration } from './artifactRollout';
import {
  DataRetention,
  DataRetentionDisplay,
  resolveDataRetentionForDisplay,
} from '../../../libs/janitor/data-retention';
import {
  ConfigConflict,
  SecretUnavailable,
} from '../../../libs/errors/encryption.errors';
import { currentReplaceGrant } from '../../../libs/secrets/replaceUnreadable';

const logger = Logger.getInstance({
  service: 'PlatformSettingsUtil',
});

const FLAG_REGISTRY: readonly PlatformFeatureFlagDef[] = [
  ...PLATFORM_FEATURE_FLAGS,
  ...EDITION_PLATFORM_FEATURE_FLAGS,
];

/** Harness rollout settings that are not booleans, so they cannot be Labs flags. */
export type AgentHarnessPlatformSettings = {
  /** Model families allowed on the durable harness; null allows every family. */
  modelFamilies: string[] | null;
};

/** Upstream's two fields are required; the store fills the rest, and a reader of one takes its default when absent. */
export type PlatformSettings = {
  fileUploadMaxSizeBytes: number;
  /** Every listed flag's value: the admin's override, else the release default. */
  featureFlags: Record<string, boolean>;
  /** UX1: only the flags an admin changed; the rest follow their release default. */
  featureFlagOverrides?: Record<string, boolean>;
  notices?: PlatformNotices;
  agentHarness?: AgentHarnessPlatformSettings;
  /** Stored values with defaults filled in, no environment overrides. */
  dataRetention?: DataRetentionDisplay;
  /** Language agents answer in; '' leaves each agent to its own prompt and the user's language. */
  responseLanguage?: string;
  /** Screen language for people who have not chosen their own; '' keeps the app's default. */
  defaultLanguage?: string;
};

const parseAgentHarnessSettings = (
  value: unknown,
): AgentHarnessPlatformSettings => {
  const families =
    value && typeof value === 'object'
      ? (value as { modelFamilies?: unknown }).modelFamilies
      : undefined;
  return {
    modelFamilies:
      Array.isArray(families) && families.every((f) => typeof f === 'string')
        ? families
        : null,
  };
};

/**
 * A stored settings value decrypted; `{}` when none was saved. One that is stored but cannot be read raises
 * SecretUnavailable (503): answering the defaults instead would turn back on a feature the admin turned off.
 */
function decodeStoredPlatformSettings(
  encrypted: string | null,
): Record<string, unknown> {
  if (!encrypted) return {};
  const key = configPaths.platform.settings;
  const stored = decodeStored<unknown>(key, encrypted, configCipher());
  if (stored === null || typeof stored !== 'object' || Array.isArray(stored)) {
    throw new SecretUnavailable('unknown_format', key);
  }
  return stored as Record<string, unknown>;
}

/**
 * The settings a save merges into, with the bytes read. Under an explicit replacement (an admin session's
 * `replaceUnreadable`, see libs/secrets/replaceUnreadable.ts) settings that cannot be read are taken as absent
 * (`replacing`), so the save starts from the request alone. Any other unreadable value still raises (503).
 */
async function readPlatformSettingsForSave(
  keyValueStoreService: Pick<KeyValueStoreService, 'get'>,
): Promise<{
  stored: Record<string, unknown>;
  raw: string | null;
  replacing: boolean;
}> {
  const raw = await keyValueStoreService.get<string>(
    configPaths.platform.settings,
  );
  try {
    return { stored: decodeStoredPlatformSettings(raw), raw, replacing: false };
  } catch (error) {
    if (!(error instanceof SecretUnavailable) || !currentReplaceGrant())
      throw error;
    return { stored: {}, raw: null, replacing: true };
  }
}

/** The settings a save starts from (see readPlatformSettingsForSave). */
export async function getPlatformSettingsForSave(
  keyValueStoreService: Pick<KeyValueStoreService, 'get'>,
): Promise<PlatformSettings> {
  return platformSettingsOf(
    (await readPlatformSettingsForSave(keyValueStoreService)).stored,
  );
}

/** The settings document as stored (decrypted); `{}` when none was saved. An unreadable one raises. */
export async function readStoredPlatformSettings(
  keyValueStoreService: Pick<KeyValueStoreService, 'get'>,
): Promise<Record<string, unknown>> {
  return decodeStoredPlatformSettings(
    await keyValueStoreService.get<string>(configPaths.platform.settings),
  );
}

/** The settings as every reader sees them: each flag's effective value; reading never writes (UX1). */
export function platformSettingsOf(
  stored: Record<string, unknown>,
): PlatformSettings {
  const state = readFlagState(stored, FLAG_REGISTRY);
  const size = stored['fileUploadMaxSizeBytes'];
  return {
    fileUploadMaxSizeBytes:
      typeof size === 'number' && size > 0
        ? size
        : KB_UPLOAD_LIMITS.defaultMaxFileSizeBytes,
    featureFlags: effectiveFlags(state.overrides, FLAG_REGISTRY),
    featureFlagOverrides: state.overrides,
    notices: state.notices,
    agentHarness: parseAgentHarnessSettings(stored['agentHarness']),
    dataRetention: resolveDataRetentionForDisplay(stored['dataRetention']),
    responseLanguage:
      typeof stored['responseLanguage'] === 'string'
        ? stored['responseLanguage']
        : '',
    defaultLanguage:
      typeof stored['defaultLanguage'] === 'string'
        ? stored['defaultLanguage']
        : '',
  };
}

/**
 * Shared utility to fetch and parse platform settings from the key-value store.
 * Handles decryption, parsing, and applying defaults.
 */
export async function getPlatformSettingsFromStore(
  keyValueStoreService: Pick<KeyValueStoreService, 'get'>,
): Promise<PlatformSettings> {
  return platformSettingsOf(
    await readStoredPlatformSettings(keyValueStoreService),
  );
}

/** The AI models config as stored (decrypted), or null when none has been saved. */
export async function readStoredAiModelsConfig(
  keyValueStoreService: Pick<KeyValueStoreService, 'get'>,
): Promise<Record<string, unknown> | null> {
  const encryptedAIConfig = await keyValueStoreService.get<string>(
    configPaths.aiModels,
  );
  if (!encryptedAIConfig) {
    return null;
  }
  return decodeStored<Record<string, unknown>>(
    configPaths.aiModels,
    encryptedAIConfig,
    configCipher(),
  );
}

/** What the admin saw before a save (UX2): the value of each setting it sends, as its page showed it. */
export interface PlatformSettingsExpected {
  featureFlags?: Record<string, boolean>;
  fileUploadMaxSizeBytes?: number;
  responseLanguage?: string;
  defaultLanguage?: string;
}

export interface PlatformSettingsSave extends FlagChanges {
  fileUploadMaxSizeBytes?: number;
  agentHarness?: AgentHarnessPlatformSettings;
  /** Replaces the stored value as a whole; omitted keeps it. */
  dataRetention?: DataRetention;
  responseLanguage?: string;
  defaultLanguage?: string;
  expected?: PlatformSettingsExpected;
}

/** The reason code of a save that would overwrite someone else's newer choice (UX2 LC-2). */
export const LABS_CHANGED = 'labs_changed';
/** Compare-and-set rounds lost to other writers before the save gives up with `labs_changed`. */
export const MAX_SETTINGS_SAVE_ATTEMPTS = 5;

/**
 * The settings this save would decide on a value someone else changed since
 * the admin read it: what was expected is no longer stored, and what is
 * stored is not what the admin sends. A setting already at the sent value
 * has nothing to decide; a setting sent without an expected value is the
 * request of an older page and is applied as before.
 */
export function staleChoices(
  current: PlatformSettings,
  save: PlatformSettingsSave,
): string[] {
  const stale: string[] = [];
  const expected = save.expected ?? {};
  for (const [key, value] of Object.entries(save.featureFlags ?? {})) {
    const seen = expected.featureFlags?.[key];
    const now = current.featureFlags[key];
    if (seen !== undefined && now !== seen && now !== value) stale.push(key);
  }
  const size = save.fileUploadMaxSizeBytes;
  const seenSize = expected.fileUploadMaxSizeBytes;
  if (
    size !== undefined &&
    seenSize !== undefined &&
    current.fileUploadMaxSizeBytes !== seenSize &&
    current.fileUploadMaxSizeBytes !== size
  ) {
    stale.push('fileUploadMaxSizeBytes');
  }
  for (const key of ['responseLanguage', 'defaultLanguage'] as const) {
    const language = save[key];
    const seenLanguage = expected[key];
    if (
      language !== undefined &&
      seenLanguage !== undefined &&
      current[key] !== seenLanguage &&
      current[key] !== language
    ) {
      stale.push(key);
    }
  }
  return stale.sort();
}

/**
 * A `dataRetention` save without `tasks` keeps the stored task switches: a client that sends only the durations
 * must not switch a task the admin turned off (or to dry-run) back to its default.
 */
export function keepTaskSwitches(
  sent: DataRetention,
  stored: unknown,
): DataRetention {
  if (sent.tasks !== undefined) return sent;
  const tasks =
    stored !== null && typeof stored === 'object' && !Array.isArray(stored)
      ? (stored as DataRetention).tasks
      : undefined;
  return tasks === undefined ? sent : { ...sent, tasks };
}

export class PlatformSettingsChanged extends Error {
  constructor(readonly stale: string[]) {
    super(LABS_CHANGED);
    this.name = 'PlatformSettingsChanged';
  }
}

/**
 * One admin save of the platform settings, as a compare-and-set on the
 * stored document (UX2, UX1 OI-4): each round reads the document, merges
 * this save into it and writes only if nobody wrote in between, so two
 * admins saving different settings both land. A save that would decide a
 * setting someone else changed since the admin read it is refused with
 * `PlatformSettingsChanged` before anything is written; so is one that loses
 * every round. Settings the save does not send keep what is stored.
 */
export async function savePlatformSettings(
  keyValueStoreService: KeyValueStoreService,
  save: PlatformSettingsSave,
  now: () => Date = () => new Date(),
): Promise<PlatformSettings> {
  const key = configPaths.platform.settings;
  for (let attempt = 1; attempt <= MAX_SETTINGS_SAVE_ATTEMPTS; attempt += 1) {
    const { stored, raw, replacing } =
      await readPlatformSettingsForSave(keyValueStoreService);
    const current = platformSettingsOf(stored);
    const stale = staleChoices(current, save);
    if (stale.length > 0) throw new PlatformSettingsChanged(stale);
    const flags = applyFlagChanges(
      readFlagState(stored, FLAG_REGISTRY),
      { featureFlags: save.featureFlags, notices: save.notices },
      FLAG_REGISTRY,
    );
    const next: Record<string, unknown> = {
      ...stored,
      fileUploadMaxSizeBytes:
        save.fileUploadMaxSizeBytes ?? current.fileUploadMaxSizeBytes,
      featureFlagsVersion: FEATURE_FLAGS_VERSION,
      featureFlags: flags.overrides,
      notices: flags.notices,
      agentHarness: save.agentHarness ?? current.agentHarness,
      ...(save.dataRetention !== undefined
        ? {
            dataRetention: keepTaskSwitches(
              save.dataRetention,
              stored.dataRetention,
            ),
          }
        : {}),
      responseLanguage: save.responseLanguage ?? current.responseLanguage,
      defaultLanguage: save.defaultLanguage ?? current.defaultLanguage,
      updatedAt: now().toISOString(),
    };
    // Server-side only, never taken from the request: the artifact-read generation follows the effective flags.
    next[GENERATION_KEY] = nextGeneration(
      stored[GENERATION_KEY],
      current.featureFlags,
      platformSettingsOf(next).featureFlags,
    );
    if (replacing) {
      // updateConfig checks the grant, swaps against the unreadable bytes once and audits it; a value someone saved
      // meanwhile is theirs, a 409.
      await updateConfig<Record<string, unknown>>(
        keyValueStoreService,
        configCipher(),
        key,
        (saved) => {
          if (saved !== null) throw new ConfigConflict(key);
          return next;
        },
        { maxAttempts: 1 },
      );
      return platformSettingsOf(next);
    }
    const encrypted = configCipher().encrypt(JSON.stringify(next));
    if (await keyValueStoreService.compareAndSet<string>(key, raw, encrypted)) {
      return platformSettingsOf(next);
    }
    logger.info('platform_settings.save_raced', {
      attempt,
      maxAttempts: MAX_SETTINGS_SAVE_ATTEMPTS,
    });
  }
  throw new PlatformSettingsChanged([]);
}
