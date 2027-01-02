import { NextFunction, Request, Response } from 'express';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { Logger } from '../../../libs/services/logger.service';
import { loadConfigurationManagerConfig } from '../config/config';
import { flagSafeValue } from '../../../libs/secrets/secretKeys';
import { PLATFORM_FEATURE_FLAGS } from '../constants/constants';
import { getPlatformSettingsFromStore } from './util';
import {
  FAIL_FAST_CACHE_TIMEOUT_MS,
  withTimeout,
} from '../../../libs/services/cache/fail-fast-cache';

const logger = Logger.getInstance({ service: 'LabsFlag' });

/**
 * Where a request's Labs flags are read from; null while no store can be read yet. A build that keeps settings per
 * workspace supplies its own at boot, so each workspace's Labs switch decides for that workspace.
 */
export type LabsFlagSettingsSource = () => {
  store: () => Promise<Pick<KeyValueStoreService, 'get'>>;
} | null;

const readSettingsDocument: LabsFlagSettingsSource = () => {
  const store = KeyValueStoreService.getInstance(
    loadConfigurationManagerConfig(),
  );
  return store.isConnected() ? { store: () => Promise.resolve(store) } : null;
};

let resolveSource: LabsFlagSettingsSource = readSettingsDocument;

/** Replaces where the flags are read from; no argument restores the default. */
export function setLabsFlagSettingsSource(
  fn: LabsFlagSettingsSource = readSettingsDocument,
): void {
  resolveSource = fn;
}

/**
 * The flag's effective value: the admin's choice, else its Labs default. Settings that cannot be read answer the
 * flag's safe value (`flagSafeValue`), as `PlatformFeatureFlags` does, so an admin's opt-out is never undone.
 */
export async function isLabsFlagOn(key: string): Promise<boolean> {
  try {
    const source = resolveSource();
    if (!source) return flagSafeValue(key) === true;
    // A hung store answers the safe value after a short wait instead of holding the request.
    const { featureFlags } = await withTimeout(
      getPlatformSettingsFromStore(await source.store()),
      FAIL_FAST_CACHE_TIMEOUT_MS,
    );
    return (
      featureFlags[key] ??
      PLATFORM_FEATURE_FLAGS.find((d) => d.key === key)?.defaultEnabled ??
      false
    );
  } catch (error) {
    logger.warn('labs_flag.read_failed', {
      flag: key,
      error_class: error instanceof Error ? error.name : typeof error,
    });
    return flagSafeValue(key) === true;
  }
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
  value !== null && typeof value === 'object' && !Array.isArray(value);

/**
 * Removes `field` from the request body (or from the object `holder` names in it) while the flag is off, so the
 * request goes on as if it had not sent it. Runs after sign-in (a build with settings per workspace reads the
 * caller's workspace).
 */
export const dropBodyFieldWhileLabsFlagOff =
  (key: string, field: string, holder?: string) =>
  async (req: Request, _res: Response, next: NextFunction): Promise<void> => {
    try {
      const body: unknown = req.body;
      const target =
        holder === undefined ? body : isRecord(body) ? body[holder] : undefined;
      if (isRecord(target) && field in target && !(await isLabsFlagOn(key))) {
        Reflect.deleteProperty(target, field);
      }
      next();
    } catch (error) {
      next(error);
    }
  };

/** A chat request's reasoning effort counts only while admins let people choose it (on unless turned off). */
export const reasoningEffortChoice = dropBodyFieldWhileLabsFlagOff(
  'ENABLE_REASONING_EFFORT_CHOICE',
  'reasoningEffort',
);

/** The same for the chat a new schedule starts: its effort sits in the schedule's `input`. */
export const scheduleReasoningEffortChoice = dropBodyFieldWhileLabsFlagOff(
  'ENABLE_REASONING_EFFORT_CHOICE',
  'reasoningEffort',
  'input',
);
