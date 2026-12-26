/**
 * Keeps this process's consent and collection gauge in step with the install's
 * stored Data Collection setting, at start-up, on a local change and on a timer. The push plug-in does this in its own loop; a build without it
 * runs this instead, so what is recorded does not depend on how it is sent.
 */
import { detachedInterval } from '../../libs/context/orgContext';
import { EncryptionService } from '../../libs/encryptor/encryptor';
import { readConfig } from '../../libs/secrets/updateConfig';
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

// The key watch fires only for writes made in this container (Redis, PostgreSQL); the re-read catches the others.
// Where recording waits for consent an opt-out applies within seconds, as in the Python services.
export const COLLECTION_SETTING_REREAD_MS = COLLECTION_NEEDS_CONSENT
  ? 5_000
  : 300_000;

/** The stored switch; the edition default when it was never set. A stored value that cannot be read throws. */
export async function storedSwitch(kv: KeyValueStoreService): Promise<boolean> {
  const cfg = loadConfigurationManagerConfig();
  const { value: stored } = await readConfig<Record<string, unknown>>(
    kv,
    EncryptionService.getInstance(cfg.algorithm, cfg.secretKey),
    configPaths.metricsCollection,
  );
  const value = stored?.[keyValues.ENABLE_METRIC_COLLECTION];
  if (typeof value === 'boolean') return value;
  if (typeof value === 'string' && value.trim() !== '')
    return value.trim().toLowerCase() === 'true';
  return METRICS_CONSENT_DEFAULT;
}

/**
 * Reads the stored setting once and applies it, unless `mayApply` refuses (a newer read was
 * applied meanwhile). A failed or unreadable read throws: neither is the edition default.
 */
export async function applyStoredCollectionSetting(
  kv: KeyValueStoreService,
  mayApply: () => boolean = () => true,
): Promise<void> {
  const enabled = await storedSwitch(kv);
  // Reads can complete out of order (PostgreSQL); an older one must not undo a newer one.
  if (!mayApply()) return;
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

/**
 * Applies the stored setting now, on every local change and every `intervalMs`; a failed
 * read keeps the last applied one. Returns the re-read timer, for the caller to clear.
 */
export function watchStoredCollectionSetting(
  kv: KeyValueStoreService,
  logger: Logger,
  intervalMs: number = COLLECTION_SETTING_REREAD_MS,
): NodeJS.Timeout {
  // One warning per outage, not one per re-read.
  let failing = false;
  // Newest applied, not newest started: reads slower than the interval must still apply.
  let started = 0;
  let applied = 0;
  const apply = (): void => {
    const mine = ++started;
    applyStoredCollectionSetting(kv, () => {
      if (mine < applied) return false;
      applied = mine;
      return true;
    }).then(
      () => {
        failing = false;
      },
      (err: unknown) => {
        const fields = {
          error_class: err instanceof Error ? err.name : typeof err,
        };
        if (failing)
          logger.debug('telemetry.collection_setting.read_failed', fields);
        else logger.warn('telemetry.collection_setting.read_failed', fields);
        failing = true;
      },
    );
  };
  apply();
  void kv
    .watchKey(configPaths.metricsCollection, apply)
    .catch((err: unknown) => {
      logger.warn('telemetry.collection_setting.watch_failed', {
        error_class: err instanceof Error ? err.name : typeof err,
      });
    });
  return detachedInterval(apply, intervalMs);
}
