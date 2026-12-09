import { EncryptionService } from '../../encryptor/encryptor';
import { loadConfigurationManagerConfig } from '../../../modules/configuration_manager/config/config';
import { configPaths } from '../../../modules/configuration_manager/paths/paths';
import {
  ResolvedRetention,
  resolveDataRetention,
} from '../../janitor/data-retention';
import type { JanitorKv } from './types';

/**
 * `dataRetention` from the stored platform settings, failing closed: a value that cannot be decrypted or parsed
 * throws, so the tick is skipped instead of running on defaults that may be shorter than what the admin chose.
 */
export async function readRetention(
  kv: Pick<JanitorKv, 'get'>,
  env: NodeJS.ProcessEnv = process.env,
): Promise<ResolvedRetention> {
  const encrypted = await kv.get<string>(configPaths.platform.settings);
  if (!encrypted) return resolveDataRetention(undefined, env);
  const cfg = loadConfigurationManagerConfig();
  const stored: unknown = JSON.parse(
    EncryptionService.getInstance(cfg.algorithm, cfg.secretKey).decrypt(
      encrypted,
    ),
  );
  if (stored === null || typeof stored !== 'object' || Array.isArray(stored))
    throw new Error('the platform settings are not an object');
  return resolveDataRetention(
    (stored as Record<string, unknown>).dataRetention,
    env,
  );
}

let janitorRetention: (() => Promise<ResolvedRetention>) | undefined;

/** Set by the runner's owner: where request-path clean-ups read `dataRetention` (the same store the janitor reads). */
export function setJanitorRetentionReader(
  reader: (() => Promise<ResolvedRetention>) | undefined,
): void {
  janitorRetention = reader;
}

/** `dataRetention` as the janitor reads it; undefined while the janitor is not running. Throws like `readRetention`. */
export async function readJanitorRetention(): Promise<
  ResolvedRetention | undefined
> {
  return janitorRetention?.();
}
