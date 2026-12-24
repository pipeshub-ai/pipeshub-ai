import { RequestHandler } from 'express';
import { Container } from 'inversify';
import {
  SetupKind,
  SetupRequiredError,
} from '../../../libs/errors/setup-required.error';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { Logger } from '../../../libs/services/logger.service';
import { classifyError } from '../../../libs/utils/error-class';
import { getOrgRepository } from '../../../libs/repositories/org';
import { isUserOrgAdmin } from '../../user_management/services/user-admin.service';
import { parseKvObject } from '../../../libs/utils/kv-object.utils';
import {
  FAIL_FAST_CACHE_TIMEOUT_MS,
  withTimeout,
} from '../../../libs/services/cache/fail-fast-cache';
import { configPaths } from '../paths/paths';

const logger = Logger.getInstance({ service: 'ConfigurationManager' });

/** Reads a setting the setup gates look at. */
export type SetupSettingsReader = (
  keyValueStoreService: Pick<KeyValueStoreService, 'get'>,
  key: string,
) => Promise<string | null>;

let reader: SetupSettingsReader = (keyValueStoreService, key) =>
  keyValueStoreService.get<string>(key);

/** For a build that keeps these settings somewhere else than one install-wide key each. */
export const useSetupSettingsReader = (next: SetupSettingsReader): void => {
  reader = next;
};

// A hung store (Redis paused) must not hang the upload: the gates give up fast and let it through.
export const readSetupSetting: SetupSettingsReader = (
  keyValueStoreService,
  key,
) => withTimeout(reader(keyValueStoreService, key), FAIL_FAST_CACHE_TIMEOUT_MS);

let lockedReader: (req: unknown) => Promise<readonly SetupKind[]> = () =>
  Promise.resolve([]);

/** For a build where some callers cannot set one of these, admin or not. */
export const useSetupLockedReader = (next: typeof lockedReader): void => {
  lockedReader = next;
};

/** The refusal for `missing`, saying whether this caller is an admin who can fix it. Unknown counts as not. */
export const setupRequired = async (
  req: unknown,
  missing: readonly SetupKind[],
): Promise<SetupRequiredError> => {
  let locked: readonly SetupKind[] = [];
  try {
    const all = await withTimeout(
      lockedReader(req),
      FAIL_FAST_CACHE_TIMEOUT_MS,
    );
    locked = missing.filter((kind) => all.includes(kind));
  } catch (error: unknown) {
    logger.warn('Could not read what the caller may set up', {
      error_class: classifyError(error),
    });
  }
  const { user } = req as { user?: { userId?: string; orgId?: string } };
  let canFix = false;
  if (user?.userId && user.orgId && locked.length < missing.length) {
    try {
      canFix = await withTimeout(
        isUserOrgAdmin(user.userId, user.orgId),
        FAIL_FAST_CACHE_TIMEOUT_MS,
      );
    } catch (error: unknown) {
      logger.warn('Could not read the caller role for a setup refusal', {
        error_class: classifyError(error),
      });
    }
  }
  return new SetupRequiredError(missing, canFix, locked);
};

let storageChooser: (orgId: string) => Promise<string> = (orgId) =>
  Promise.resolve(orgId);

/** For a build where the install's boot storage is another organization's to choose. */
export const useStorageChooserOrg = (next: typeof storageChooser): void => {
  storageChooser = next;
};

/**
 * Whether no admin has chosen the file storage yet. The server writes a bare `local` at first boot;
 * a save adds `local` details (or another type). Finishing the old setup wizard counts as a choice too.
 * Has no time limit of its own: the settings read needs the answer, only a gate can go on without it.
 */
export const isStoragePending = async (
  stored: string | null,
  orgId: string | undefined,
): Promise<boolean> => {
  const config = stored
    ? (parseKvObject(stored) as {
        storageType?: unknown;
        local?: unknown;
      } | null)
    : null;
  if (config?.storageType !== 'local' || config.local !== undefined)
    return false;
  if (!orgId) return true;
  const chooser = await storageChooser(orgId);
  const org = await getOrgRepository().getOnboardingStatus(chooser);
  return org?.onBoardingStatus !== 'configured';
};

/**
 * Refuses with `SETUP_REQUIRED` until the file storage has been chosen.
 * Lets the request through when that can't be read.
 */
export const requireConfirmedStorage =
  (keyValueStoreService?: Pick<KeyValueStoreService, 'get'>): RequestHandler =>
  async (req, _res, next) => {
    if (keyValueStoreService === undefined) {
      next();
      return;
    }
    let pending = false;
    try {
      const stored = await readSetupSetting(
        keyValueStoreService,
        configPaths.storageService,
      );
      const { user } = req as { user?: { orgId?: string } };
      pending = await withTimeout(
        isStoragePending(stored, user?.orgId),
        FAIL_FAST_CACHE_TIMEOUT_MS,
      );
    } catch (error: unknown) {
      logger.warn('Could not read the storage setting; the request goes on', {
        error_class: classifyError(error),
      });
    }
    next(pending ? await setupRequired(req, ['storage']) : undefined);
  };

/**
 * The same gate, built from the app container. A route that sits in a module with its own rules on reading
 * configuration (the agent harness) uses this and never touches the store itself.
 */
export const requireConfirmedStorageIn = (
  container: Container,
): RequestHandler =>
  requireConfirmedStorage(
    container.isBound('KeyValueStoreService')
      ? container.get<KeyValueStoreService>('KeyValueStoreService')
      : undefined,
  );
