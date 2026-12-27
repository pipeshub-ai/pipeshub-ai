import { SecretUnavailable } from '../errors/encryption.errors';
import { SECRET_KEY_REGISTRY } from './secretKeys';
import { Cipher, RawKv, readConfig } from './updateConfig';

export const RECOVER_COMMAND = 'python -m app.config.recover_main list';
export const RECOVERY_RUNBOOK = 'docs/deployment/lost-secret-key-recovery.md';

/** Whether an error is, or was caused by, a stored value that cannot be read. */
export const causedByUnreadable = (error: unknown): boolean => {
  let current: unknown = error;
  for (let i = 0; i < 20 && current; i++) {
    if (current instanceof SecretUnavailable) return true;
    current = (current as { cause?: unknown }).cause;
  }
  return false;
};

/** The start-up keys (registry bootKeys) this service reads that are stored and cannot be read with this key. */
export const unreadableBootKeys = async (
  kv: Pick<RawKv, 'get'>,
  cipher: Cipher,
  service: string,
): Promise<string[]> => {
  const keys: string[] = [];
  for (const [key, entry] of Object.entries(SECRET_KEY_REGISTRY.bootKeys)) {
    if (!entry.readBy.includes(service)) continue;
    try {
      await readConfig<unknown>(kv, cipher, key);
    } catch (error) {
      if (error instanceof SecretUnavailable) keys.push(key);
    }
  }
  return keys;
};

/** The one line a service logs before it exits on unreadable start-up values (Python's boot_message is the same). */
export const bootMessage = (keys: string[]): string =>
  `Stored configuration cannot be read with this SECRET_KEY (keys: ${keys.length ? keys.join(', ') : 'see the lines above'}). Restore the previous SECRET_KEY, or run: ${RECOVER_COMMAND} (see ${RECOVERY_RUNBOOK})`;
