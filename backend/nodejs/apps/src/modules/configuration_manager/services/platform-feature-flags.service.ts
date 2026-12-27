import {
  FAIL_FAST_CACHE_TIMEOUT_MS,
  withTimeout,
} from '../../../libs/services/cache/fail-fast-cache';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { IClock, systemClock } from '../../../libs/types/clock';
import { Logger } from '../../../libs/services/logger.service';
import { PLATFORM_FEATURE_FLAGS } from '../constants/constants';
import { getPlatformSettingsFromStore } from '../utils/util';
import { flagSafeValue } from '../../../libs/secrets/secretKeys';

export interface IFeatureFlags {
  /** Never throws. */
  isEnabled(key: string): Promise<boolean>;
}

const logger = Logger.getInstance({ service: 'PlatformFeatureFlags' });

export class PlatformFeatureFlags implements IFeatureFlags {
  private lastGood: Record<string, boolean> | null = null;
  private fetchedAt = 0;
  private inflight: Promise<Record<string, boolean> | null> | null = null;

  constructor(
    private readonly kv: KeyValueStoreService,
    private readonly clock: IClock = systemClock,
    private readonly ttlMs = 10_000,
  ) {}

  async isEnabled(key: string): Promise<boolean> {
    let flags: Record<string, boolean> | null = null;
    try {
      flags = await this.load();
      if (flags && typeof flags[key] === 'boolean') {
        return flags[key];
      }
    } catch (error) {
      logger.warn('Feature flag lookup failed; using its safe value', {
        key,
        error,
      });
    }
    // Settings that could not be read are not "never saved": the flag's safe value, so an admin's opt-out is kept.
    if (flags === null) return flagSafeValue(key) === true;
    return (
      PLATFORM_FEATURE_FLAGS.find((d) => d.key === key)?.defaultEnabled ?? false
    );
  }

  private async load(): Promise<Record<string, boolean> | null> {
    if (this.lastGood && this.clock.now() - this.fetchedAt < this.ttlMs) {
      return this.lastGood;
    }
    if (!this.inflight) {
      this.inflight = this.refresh().finally(() => {
        this.inflight = null;
      });
    }
    return this.inflight;
  }

  private async refresh(): Promise<Record<string, boolean> | null> {
    try {
      const { featureFlags } = await withTimeout(
        getPlatformSettingsFromStore(this.kv),
        FAIL_FAST_CACHE_TIMEOUT_MS,
      );
      this.lastGood = featureFlags;
    } catch (error) {
      logger.warn('Platform settings read failed; serving last good value', {
        // False: nothing was read yet, so the flags answer their safe values.
        has_last_good: this.lastGood !== null,
        error,
      });
    }
    // Also after a failure: a hung store (Redis paused) costs one timeout per TTL, not one per request.
    this.fetchedAt = this.clock.now();
    return this.lastGood;
  }
}
