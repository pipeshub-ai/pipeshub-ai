import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { configPaths } from '../paths/paths';
import { PLATFORM_FEATURE_FLAGS } from '../constants/constants';
import { KB_UPLOAD_LIMITS } from '../../knowledge_base/constants/kb.constants';
import { decodeStored } from '../../../libs/secrets/updateConfig';
import { configCipher } from '../../../libs/secrets/configCipher';

export type PlatformSettings = {
  fileUploadMaxSizeBytes: number;
  featureFlags: Record<string, boolean>;
};

/**
 * Shared utility to fetch and parse platform settings from the key-value store.
 * Handles decryption, parsing, and applying defaults.
 */
export async function getPlatformSettingsFromStore(
  keyValueStoreService: Pick<KeyValueStoreService, 'get'>,
): Promise<PlatformSettings> {
  const encrypted = await keyValueStoreService.get<string>(
    configPaths.platform.settings,
  );

  const defaults: PlatformSettings = {
    fileUploadMaxSizeBytes: KB_UPLOAD_LIMITS.defaultMaxFileSizeBytes,
    featureFlags: {} as Record<string, boolean>,
  };

  type PlatformSettingsStored = Partial<{
    fileUploadMaxSizeBytes: number;
    featureFlags: Record<string, boolean>;
  }>;

  // Absent means the defaults. A stored value that cannot be read raises SecretUnavailable (503): answering the
  // defaults instead would turn back on a feature the admin turned off.
  const stored: PlatformSettingsStored | null = encrypted
    ? decodeStored<PlatformSettingsStored>(
        configPaths.platform.settings,
        encrypted,
        configCipher(),
      )
    : null;

  const base = stored && typeof stored === 'object' ? stored : {};

  const settings: PlatformSettings = {
    fileUploadMaxSizeBytes:
      typeof base.fileUploadMaxSizeBytes === 'number' &&
      base.fileUploadMaxSizeBytes > 0
        ? base.fileUploadMaxSizeBytes
        : defaults.fileUploadMaxSizeBytes,
    featureFlags: (() => {
      const current: Record<string, boolean> =
        base.featureFlags && typeof base.featureFlags === 'object'
          ? base.featureFlags
          : {};
      // Ensure all known flags are present with a default
      for (const def of PLATFORM_FEATURE_FLAGS) {
        if (typeof current[def.key] === 'undefined') {
          current[def.key] = !!def.defaultEnabled;
        }
      }
      return current;
    })(),
  };

  return settings;
}

/** The AI models config as stored (decrypted), or null when none has been saved. */
export async function readStoredAiModelsConfig(
  keyValueStoreService: KeyValueStoreService,
): Promise<Record<string, unknown> | null> {
  const encryptedAIConfig = await keyValueStoreService.get<string>(
    configPaths.aiModels,
  );
  if (!encryptedAIConfig) {
    return null;
  }
  return decodeStored<Record<string, unknown>>(
    configPaths.aiModels,
    encryptedAIConfig,
    configCipher(),
  );
}
