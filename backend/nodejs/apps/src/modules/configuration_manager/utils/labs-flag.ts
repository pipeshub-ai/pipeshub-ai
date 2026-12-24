import { NextFunction, Request, Response } from 'express';
import { ForbiddenError } from '../../../libs/errors/http.errors';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { Logger } from '../../../libs/services/logger.service';
import { loadConfigurationManagerConfig } from '../config/config';
import { getPlatformSettingsFromStore } from './util';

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
 * The flag's effective value. When the settings cannot be read it answers `whenUnreadable`: a switch that guards a
 * feature people already use passes `true`, so a store outage never takes the feature away.
 */
export async function isLabsFlagOn(
  key: string,
  whenUnreadable: boolean,
): Promise<boolean> {
  try {
    const source = resolveSource();
    if (!source) return whenUnreadable;
    const { featureFlags } = await getPlatformSettingsFromStore(
      await source.store(),
    );
    return featureFlags[key] ?? whenUnreadable;
  } catch (error) {
    logger.warn('labs_flag.read_failed', {
      flag: key,
      error_class: error instanceof Error ? error.name : typeof error,
    });
    return whenUnreadable;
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
  (key: string, field: string, whenUnreadable: boolean, holder?: string) =>
  async (req: Request, _res: Response, next: NextFunction): Promise<void> => {
    try {
      const body: unknown = req.body;
      const target = holder === undefined ? body : isRecord(body) ? body[holder] : undefined;
      if (
        isRecord(target) &&
        field in target &&
        !(await isLabsFlagOn(key, whenUnreadable))
      ) {
        delete target[field];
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
  true,
);

/** The same for the chat a new schedule starts: its effort sits in the schedule's `input`. */
export const scheduleReasoningEffortChoice = dropBodyFieldWhileLabsFlagOff(
  'ENABLE_REASONING_EFFORT_CHOICE',
  'reasoningEffort',
  true,
  'input',
);

/** Refuses the request with 403 `message` while the flag is off. */
export const requireLabsFlag =
  (key: string, message: string, whenUnreadable: boolean) =>
  async (_req: Request, _res: Response, next: NextFunction): Promise<void> => {
    try {
      if (!(await isLabsFlagOn(key, whenUnreadable))) {
        throw new ForbiddenError(message);
      }
      next();
    } catch (error) {
      next(error);
    }
  };
