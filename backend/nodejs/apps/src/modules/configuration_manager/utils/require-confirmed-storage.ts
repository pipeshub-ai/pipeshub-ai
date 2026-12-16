import { RequestHandler } from 'express';
import { Container } from 'inversify';
import { SetupRequiredError } from '../../../libs/errors/setup-required.error';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { Logger } from '../../../libs/services/logger.service';
import { classifyError } from '../../../libs/utils/error-class';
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

/**
 * Refuses with `SETUP_REQUIRED` until an admin has saved the file storage once.
 * Only a fresh install carries `confirmPending`, so an upgrade blocks nobody.
 * Lets the request through when the setting can't be read.
 */
export const requireConfirmedStorage =
  (keyValueStoreService?: Pick<KeyValueStoreService, 'get'>): RequestHandler =>
  async (_req, _res, next) => {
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
      pending =
        !!stored &&
        (parseKvObject(stored) as { confirmPending?: unknown } | null)
          ?.confirmPending === true;
    } catch (error: unknown) {
      logger.warn('Could not read the storage setting; the request goes on', {
        error_class: classifyError(error),
      });
    }
    next(pending ? new SetupRequiredError(['storage']) : undefined);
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
