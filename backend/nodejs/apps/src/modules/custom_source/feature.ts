import { KeyValueStoreService } from '../../libs/services/keyValueStore.service';
import { Logger } from '../../libs/services/logger.service';
import { loadConfigurationManagerConfig } from '../configuration_manager/config/config';
import { getPlatformSettingsFromStore } from '../configuration_manager/utils/util';

const logger = Logger.getInstance({ service: 'CustomSourceFeature' });

/** The ENABLE_CUSTOM_SOURCES flag. Off unless it can be read as on. */
export async function isCustomSourcesEnabled(): Promise<boolean> {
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
