/**
 * Keeps this process's consent and collection gauge in step with the install's
 * stored Data Collection setting, at start-up and whenever another process
 * changes it. The push plug-in does this in its own loop; a build without it
 * runs this instead, so what is recorded does not depend on how it is sent.
 */
import { EncryptionService } from '../../libs/encryptor/encryptor';
import type { KeyValueStoreService } from '../../libs/services/keyValueStore.service';
import type { Logger } from '../../libs/services/logger.service';
import { loadConfigurationManagerConfig } from '../../modules/configuration_manager/config/config';
import { configPaths } from '../../modules/configuration_manager/paths/paths';
import {
  COLLECTION_NEEDS_CONSENT,
  METRICS_CONSENT_DEFAULT,
} from '../../edition';
import { keyValues } from './constants';
import { eventBuffer } from './event-buffer';
import { isCollecting, setCollectionConsent } from './flag';
import { metricsBackend } from './metrics-backend';
import { setMetricCollectionEnabled } from './modules/collection-metrics';

function storedSwitch(raw: string | null | undefined): boolean {
  if (raw == null || raw === '') return METRICS_CONSENT_DEFAULT;
  let serialized = raw;
  try {
    const cfg = loadConfigurationManagerConfig();
    serialized = EncryptionService.getInstance(
      cfg.algorithm,
      cfg.secretKey,
    ).decrypt(raw);
  } catch {
    // Stored in the clear.
  }
  let value: unknown;
  try {
    value = (JSON.parse(serialized) as Record<string, unknown> | null)?.[
      keyValues.ENABLE_METRIC_COLLECTION
    ];
  } catch {
    return METRICS_CONSENT_DEFAULT;
  }
  if (typeof value === 'boolean') return value;
  if (typeof value === 'string' && value.trim() !== '')
    return value.trim().toLowerCase() === 'true';
  return METRICS_CONSENT_DEFAULT;
}

/** Reads the stored setting once and applies it. A failed read throws: an outage is not the edition default. */
export async function applyStoredCollectionSetting(
  kv: KeyValueStoreService,
): Promise<void> {
  const enabled = storedSwitch(
    await kv.get<string>(configPaths.metricsCollection),
  );
  setCollectionConsent(enabled);
  if (!COLLECTION_NEEDS_CONSENT) return;
  if (enabled) {
    // After the consent: the write is dropped while consent is off.
    setMetricCollectionEnabled('', true);
  } else if (!isCollecting()) {
    // Switched off: what was gathered before must never be sent later.
    metricsBackend.reset();
    eventBuffer.drain();
  }
}

/** Applies the stored setting now and on every change; a failed read keeps the last applied one. */
export function watchStoredCollectionSetting(
  kv: KeyValueStoreService,
  logger: Logger,
): void {
  const apply = (): void => {
    applyStoredCollectionSetting(kv).catch((err: unknown) => {
      logger.warn('telemetry.collection_setting.read_failed', {
        error_class: err instanceof Error ? err.name : typeof err,
      });
    });
  };
  apply();
  void kv
    .watchKey(configPaths.metricsCollection, apply)
    .catch((err: unknown) => {
      logger.warn('telemetry.collection_setting.watch_failed', {
        error_class: err instanceof Error ? err.name : typeof err,
      });
    });
}
