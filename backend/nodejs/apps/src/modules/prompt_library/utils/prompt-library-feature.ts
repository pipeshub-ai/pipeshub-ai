import { NextFunction, Request, Response } from 'express';
import { ForbiddenError } from '../../../libs/errors/http.errors';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { Logger } from '../../../libs/services/logger.service';
import { loadConfigurationManagerConfig } from '../../configuration_manager/config/config';
import { getPlatformSettingsFromStore } from '../../configuration_manager/utils/util';

const logger = Logger.getInstance({ service: 'PromptLibraryFeature' });

export const PROMPT_LIBRARY_DISABLED_MESSAGE =
  'The prompt library is turned off for this workspace. An admin can turn it on in Workspace > Labs.';

/**
 * Where the flag is read from; null while no store can be read yet. A build that keeps settings per workspace supplies
 * its own at boot, so each workspace's Labs switch decides for that workspace.
 */
export type PromptLibrarySettingsSource = () => {
  store: () => Promise<Pick<KeyValueStoreService, 'get'>>;
} | null;

const readSettingsDocument: PromptLibrarySettingsSource = () => {
  const store = KeyValueStoreService.getInstance(
    loadConfigurationManagerConfig(),
  );
  return store.isConnected() ? { store: () => Promise.resolve(store) } : null;
};

let resolveSource: PromptLibrarySettingsSource = readSettingsDocument;

/** Replaces where the flag is read from; no argument restores the default. */
export function setPromptLibrarySettingsSource(
  fn: PromptLibrarySettingsSource = readSettingsDocument,
): void {
  resolveSource = fn;
}

export const PromptLibraryFeature = {
  /** The ENABLE_PROMPT_LIBRARY Labs flag. Off unless it can be read as on. */
  async isEnabled(): Promise<boolean> {
    try {
      const source = resolveSource();
      if (!source) return false;
      const { featureFlags } = await getPlatformSettingsFromStore(
        await source.store(),
      );
      return featureFlags.ENABLE_PROMPT_LIBRARY === true;
    } catch (error) {
      logger.warn('Could not read the prompt library flag; leaving it off', {
        error: error instanceof Error ? error.message : String(error),
      });
      return false;
    }
  },
};

export async function requirePromptLibraryEnabled(
  _req: Request,
  _res: Response,
  next: NextFunction,
): Promise<void> {
  try {
    if (!(await PromptLibraryFeature.isEnabled())) {
      throw new ForbiddenError(PROMPT_LIBRARY_DISABLED_MESSAGE);
    }
    next();
  } catch (error) {
    next(error);
  }
}
