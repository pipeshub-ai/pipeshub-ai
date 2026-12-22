import { SecretUnavailable } from '../../../libs/errors/encryption.errors';
import { flagSafeValue } from '../../../libs/secrets/secretKeys';
import { NextFunction, Request, Response } from 'express';
import { ForbiddenError } from '../../../libs/errors/http.errors';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { Logger } from '../../../libs/services/logger.service';
import { loadConfigurationManagerConfig } from '../../configuration_manager/config/config';
import { IFeatureFlags } from '../../configuration_manager/services/platform-feature-flags.service';
import { getPlatformSettingsFromStore } from '../../configuration_manager/utils/util';

const logger = Logger.getInstance({ service: 'ProjectsFeature' });

export const PROJECTS_DISABLED_MESSAGE =
  'Projects are turned off for this workspace. An admin can turn them on in Workspace > Labs.';

/** Long enough to spare a settings read per request, short enough that a Labs toggle applies almost at once. */
const CACHE_TTL_MS = 5_000;

/** Enough for every workspace one process serves; past it the oldest answer goes first. */
const CACHE_MAX_KEYS = 10_000;

const cached = new Map<string, { value: boolean; at: number }>();

function remember(cacheKey: string, value: boolean): void {
  // Deleting first moves the key to the newest end of the Map's insertion order.
  cached.delete(cacheKey);
  if (cached.size >= CACHE_MAX_KEYS) {
    const now = Date.now();
    for (const [key, entry] of cached) {
      if (now - entry.at >= CACHE_TTL_MS) cached.delete(key);
    }
    if (cached.size >= CACHE_MAX_KEYS) {
      const oldest = cached.keys().next().value;
      if (oldest !== undefined) cached.delete(oldest);
    }
  }
  cached.set(cacheKey, { value, at: Date.now() });
}

/**
 * The cache slot this request's answer goes in, and the store to read it
 * from on a miss; null while no store can be read yet. The default reads the
 * one settings document. A build that keeps settings per workspace supplies
 * its own at boot, so each workspace's Labs switch decides for that workspace;
 * the store is resolved only on a miss because finding it can cost reads.
 */
export type ProjectsSettingsSource = () => {
  cacheKey: string;
  store: () => Promise<Pick<KeyValueStoreService, 'get'>>;
} | null;

const readSettingsDocument: ProjectsSettingsSource = () => {
  const store = ProjectsFeature.settingsStore();
  return store.isConnected()
    ? { cacheKey: '', store: () => Promise.resolve(store) }
    : null;
};

let resolveSource: ProjectsSettingsSource = readSettingsDocument;

/** Replaces where the Projects flag is read from; no argument restores the default. */
export function setProjectsSettingsSource(
  fn: ProjectsSettingsSource = readSettingsDocument,
): void {
  resolveSource = fn;
  cached.clear();
}

/** A flag source that answers for the caller's own workspace; it does its own caching. */
let flagSource: IFeatureFlags | null = null;

/**
 * Whether the ENABLE_PROJECTS Labs flag is on. Turning it off used to hide
 * only the UI while the API kept creating projects and running project chats.
 *
 * A read that cannot happen (store not connected yet) or fails answers the
 * flag's registry safe value (off), as an unreadable one does: a store that
 * cannot be reached is not "never saved", and answering the default (on)
 * would undo an admin's opt-out. The answer is not cached, so Projects
 * returns as soon as the settings read again.
 */
export const ProjectsFeature = {
  settingsStore(): KeyValueStoreService {
    return KeyValueStoreService.getInstance(loadConfigurationManagerConfig());
  },

  /**
   * Reads the flag from `flags` instead of the shared settings, for deployments that keep the flag per
   * workspace. The source sees the caller's context, so its answer is neither cached nor shared here.
   * Pass nothing to go back to the shared settings.
   */
  useFlags(flags?: IFeatureFlags): void {
    flagSource = flags ?? null;
  },

  async isEnabled(): Promise<boolean> {
    if (flagSource) {
      try {
        // eslint-disable-next-line @typescript-eslint/no-unnecessary-boolean-literal-compare -- only a real true turns Projects on
        return (await flagSource.isEnabled('ENABLE_PROJECTS')) === true;
      } catch (error) {
        logger.warn('Could not read the Projects flag; leaving Projects on', {
          error: error instanceof Error ? error.message : String(error),
        });
        return true;
      }
    }
    try {
      const source = resolveSource();
      if (!source) {
        return flagSafeValue('ENABLE_PROJECTS') === true;
      }
      const hit = cached.get(source.cacheKey);
      if (hit && Date.now() - hit.at < CACHE_TTL_MS) {
        return hit.value;
      }
      const { featureFlags } = await getPlatformSettingsFromStore(
        await source.store(),
      );
      const value = featureFlags.ENABLE_PROJECTS === true;
      remember(source.cacheKey, value);
      return value;
    } catch (error) {
      // Stored but unreadable (a changed SECRET_KEY), or a store that cannot be reached: enforce the flag's safe value,
      // never its default, so an admin's opt-out is not undone. Labs shows unreadable settings with their recovery.
      const safe = flagSafeValue('ENABLE_PROJECTS') === true;
      logger.warn(
        'Could not read the Projects flag; it is enforced as its safe value',
        {
          safe,
          unreadable: error instanceof SecretUnavailable,
          error: error instanceof Error ? error.name : 'unknown',
        },
      );
      return safe;
    }
  },

  /** Throws ForbiddenError while the flag is off. */
  async assertEnabled(): Promise<void> {
    if (!(await ProjectsFeature.isEnabled())) {
      throw new ForbiddenError(PROJECTS_DISABLED_MESSAGE);
    }
  },

  /** Drops the cached flag value, so a test sees the flag it just set. */
  resetCache(): void {
    cached.clear();
  },
};

export async function requireProjectsEnabled(
  _req: Request,
  _res: Response,
  next: NextFunction,
): Promise<void> {
  try {
    await ProjectsFeature.assertEnabled();
    next();
  } catch (error) {
    next(error);
  }
}
