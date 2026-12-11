import { NextFunction, Response } from 'express';
import { getCurrentOrgId } from '../../../libs/context/orgContext';
import { EncryptionService } from '../../../libs/encryptor/encryptor';
import { safeCause } from '../../../libs/errors/backend-error';
import type { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import { emitPlatformEvent } from '../../../libs/platform-events';
import { COLLECTION_NEEDS_CONSENT } from '../../../edition';
import { getCapability } from '../../../libs/plugins/capabilities';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { Logger } from '../../../libs/services/logger.service';
import { loadConfigurationManagerConfig } from '../../../modules/configuration_manager/config/config';
import { configPaths } from '../../../modules/configuration_manager/paths/paths';

// The service these routes have always logged under.
const logger = Logger.getInstance({
  service: 'ConfigurationManagerController',
});

/** The stored setting: every value is the string the write routes stored. */
type StoredSetting = Record<string, unknown>;

type SettingsHandler = (
  req: AuthenticatedUserRequest,
  res: Response,
  next: NextFunction,
) => Promise<void>;

const cipher = (): EncryptionService => {
  const configManagerConfig = loadConfigurationManagerConfig();
  return EncryptionService.getInstance(
    configManagerConfig.algorithm,
    configManagerConfig.secretKey,
  );
};

const getMetricsCollectionConfig = async (
  keyValueStoreService: KeyValueStoreService,
): Promise<StoredSetting> => {
  const encrypted = await keyValueStoreService.get<string>(
    configPaths.metricsCollection,
  );
  if (encrypted === null || encrypted === '') {
    return {};
  }
  let decrypted: string;
  try {
    decrypted = cipher().decrypt(encrypted);
  } catch {
    // Value may predate encryption (migration/local dev); try it as-is.
    decrypted = encrypted;
  }
  try {
    const parsed: unknown = JSON.parse(decrypted);
    return parsed !== null && typeof parsed === 'object'
      ? (parsed as StoredSetting)
      : {};
  } catch (error) {
    logger.warn(
      'Failed to parse metrics collection config, using empty config',
      { error: safeCause(error) },
    );
    return {};
  }
};

const setMetricsCollectionConfig = async (
  keyValueStoreService: KeyValueStoreService,
  config: StoredSetting,
): Promise<void> => {
  await keyValueStoreService.set<string>(
    configPaths.metricsCollection,
    cipher().encrypt(JSON.stringify(config)),
  );
};

/** Stores one field of the setting, if it changed. */
const storeField = async (
  keyValueStoreService: KeyValueStoreService,
  field: string,
  value: unknown,
): Promise<void> => {
  const metricsCollection =
    await getMetricsCollectionConfig(keyValueStoreService);
  if (value !== metricsCollection[field]) {
    metricsCollection[field] = value;
    await setMetricsCollectionConfig(keyValueStoreService, metricsCollection);
  }
};

export const toggleMetricsCollection =
  (keyValueStoreService: KeyValueStoreService): SettingsHandler =>
  async (req, res, next) => {
    try {
      const { enableMetricCollection } = req.body as {
        enableMetricCollection: unknown;
      };
      // The validator stores the switch as "true" or "false".
      const enabled = String(enableMetricCollection) !== 'false';
      // Announced before the new value is stored: whoever ships usage data
      // sends the opt-out while it is still allowed to send.
      emitPlatformEvent('org.data_collection_setting.changed', {
        orgId: getCurrentOrgId(),
        enabled,
      });

      await storeField(
        keyValueStoreService,
        'enableMetricCollection',
        enableMetricCollection,
      );

      res
        .status(200)
        .json({ message: 'Metrics collection toggled successfully' });
    } catch (error: unknown) {
      next(error);
    }
  };

export const getMetricsCollection =
  (keyValueStoreService: KeyValueStoreService): SettingsHandler =>
  async (_req, res, next) => {
    try {
      // The install secret authenticates this install's pushes: never shown.
      const { installSecret: _secret, ...metricsCollection } =
        await getMetricsCollectionConfig(keyValueStoreService);
      // A build or deployment that cannot collect says so, whatever was stored.
      const canCollect = getCapability('data-collection')?.isActive() === true;
      const shown = canCollect
        ? metricsCollection
        : { ...metricsCollection, enableMetricCollection: 'false' };
      // Where recording waits for consent, the page shows Data Collection only
      // while telemetry can run, so whatever is collected can be seen and stopped.
      res
        .status(200)
        .json(
          COLLECTION_NEEDS_CONSENT
            ? { ...shown, telemetryEnabled: canCollect }
            : shown,
        )
        .end();
    } catch (error: unknown) {
      next(error);
    }
  };

export const setMetricsCollectionPushInterval =
  (keyValueStoreService: KeyValueStoreService): SettingsHandler =>
  async (req, res, next) => {
    try {
      const { pushIntervalMs } = req.body as { pushIntervalMs: unknown };
      await storeField(keyValueStoreService, 'pushIntervalMs', pushIntervalMs);
      res
        .status(200)
        .json({ message: 'Metrics collection push interval set successfully' });
    } catch (error: unknown) {
      next(error);
    }
  };

export const setMetricsCollectionRemoteServer =
  (keyValueStoreService: KeyValueStoreService): SettingsHandler =>
  async (req, res, next) => {
    try {
      const { serverUrl } = req.body as { serverUrl: unknown };
      await storeField(keyValueStoreService, 'serverUrl', serverUrl);
      res
        .status(200)
        .json({ message: 'Metrics collection remote server set successfully' });
    } catch (error: unknown) {
      next(error);
    }
  };
