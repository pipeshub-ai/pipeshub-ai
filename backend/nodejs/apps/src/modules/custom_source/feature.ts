import type { RequestHandler } from 'express';
import { configuredStores } from '../../libs/config/store-record';
import { ConflictError } from '../../libs/errors/http.errors';
import { KeyValueStoreService } from '../../libs/services/keyValueStore.service';
import { Logger } from '../../libs/services/logger.service';
import { loadConfigurationManagerConfig } from '../configuration_manager/config/config';
import { getPlatformSettingsFromStore } from '../configuration_manager/utils/util';

const logger = Logger.getInstance({ service: 'CustomSourceFeature' });

/** The graph stores custom sources are offered on; any other name, and none, is a no. */
const OFFERED_ON: ReadonlySet<string> = new Set(['neo4j', 'postgres']);
export const NOT_ON_THIS_STORE =
  'Custom sources are not supported on ArangoDB yet.';

export const customSourcesOffered = (
  env: Readonly<Record<string, string | undefined>> = process.env,
): boolean => OFFERED_ON.has(configuredStores(env).graph);

/** Behind authentication: the same answer whether the flag is stored as on or off. */
export const refuseWhereNotOffered: RequestHandler = (_req, _res, next) => {
  next(
    customSourcesOffered()
      ? undefined
      : new ConflictError(NOT_ON_THIS_STORE, {
          reasonCode: 'not_supported_yet',
        }),
  );
};

/** Whether a caller may go on: with the flag on, or as far as `refuseWhereNotOffered`. */
export const passes = (enabled: () => Promise<boolean>): Promise<boolean> =>
  customSourcesOffered() ? enabled() : Promise.resolve(true);

/** The ENABLE_CUSTOM_SOURCES flag. Off unless it can be read as on, and wherever custom sources are not offered. */
export async function isCustomSourcesEnabled(): Promise<boolean> {
  if (!customSourcesOffered()) return false;
  try {
    const store = KeyValueStoreService.getInstance(
      loadConfigurationManagerConfig(),
    );
    if (!store.isConnected()) return false;
    const { featureFlags } = await getPlatformSettingsFromStore(store);
    return featureFlags.ENABLE_CUSTOM_SOURCES === true;
  } catch (error) {
    logger.warn('Could not read the custom sources flag; leaving it off', {
      error: error instanceof Error ? error.message : String(error),
    });
    return false;
  }
}
