import { NextFunction, Response } from 'express';
import { getCurrentOrgId } from '../../../libs/context/orgContext';
import { EncryptionService } from '../../../libs/encryptor/encryptor';
import type { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import { emitPlatformEvent } from '../../../libs/platform-events';
import {
  COLLECTION_NEEDS_CONSENT,
  METRICS_CONSENT_DEFAULT,
} from '../../../edition';
import { getCapability } from '../../../libs/plugins/capabilities';
import {
  NO_CHANGE,
  readConfig,
  updateConfig,
} from '../../../libs/secrets/updateConfig';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { loadConfigurationManagerConfig } from '../../../modules/configuration_manager/config/config';
import { configPaths } from '../../../modules/configuration_manager/paths/paths';
import { parseBoolean } from '../../../modules/storage/utils/utils';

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

/**
 * Absent is {}. A stored value that cannot be read raises SecretUnavailable (503); plaintext is tolerated for this one
 * key only, until the startup re-encryption has run.
 */
const getMetricsCollectionConfig = async (
  keyValueStoreService: KeyValueStoreService,
): Promise<StoredSetting> => {
  const { value } = await readConfig<StoredSetting>(
    keyValueStoreService,
    cipher(),
    configPaths.metricsCollection,
  );
  return value !== null && typeof value === 'object' ? value : {};
};

/** Stores one field of the setting, if it changed: written only if nobody changed the key since it was read. */
const storeField = (
  keyValueStoreService: KeyValueStoreService,
  field: string,
  value: unknown,
): Promise<void> =>
  updateConfig<StoredSetting>(
    keyValueStoreService,
    cipher(),
    configPaths.metricsCollection,
    (current) =>
      value === current?.[field] ? NO_CHANGE : { ...current, [field]: value },
  );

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

/**
 * The switch as the usage sender reads it, so the page shows what takes effect: unset or empty takes the default,
 * a boolean or a string in any case counts, anything else reads as off. The stored value is not changed.
 */
const effectiveSwitch = (stored: unknown): string =>
  String(
    stored == null || stored === ''
      ? METRICS_CONSENT_DEFAULT
      : parseBoolean(
          typeof stored === 'boolean' || typeof stored === 'string'
            ? stored
            : null,
        ),
  );

export const getMetricsCollection =
  (keyValueStoreService: KeyValueStoreService): SettingsHandler =>
  async (_req, res, next) => {
    try {
      // The install secret authenticates this install's pushes: never shown.
      const { installSecret: _secret, ...metricsCollection } =
        await getMetricsCollectionConfig(keyValueStoreService);
      // A build or deployment that cannot collect says so, whatever was stored.
      const canCollect = getCapability('data-collection')?.isActive() === true;
      const shown = {
        ...metricsCollection,
        enableMetricCollection: canCollect
          ? effectiveSwitch(metricsCollection.enableMetricCollection)
          : 'false',
      };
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
