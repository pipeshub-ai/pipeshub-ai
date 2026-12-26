import { ConfigConflict } from '../errors/encryption.errors';
import { RawKv } from './updateConfig';

/**
 * Node-owned migration markers ('true', a small JSON state) are written as they always were: they carry no secret and
 * only Node reads them. They still never use a blind overwrite: the marker is created by compare-and-set on absent, and
 * a different earlier value is replaced only if it is still the one that was read.
 */
export const setMigrationFlag = async (
  kv: RawKv,
  key: string,
  value: string,
  maxAttempts = 5,
): Promise<void> => {
  for (let attempt = 0; attempt < maxAttempts; attempt++) {
    const raw = await kv.get<string>(key);
    if (raw === value) return;
    if (await kv.compareAndSet<string>(key, raw ?? null, value)) return;
    await new Promise((resolve) => setTimeout(resolve, 20 * (attempt + 1)));
  }
  throw new ConfigConflict(key);
};

/** Creates `key` with `value` only if nothing is stored there. Returns false when something already is. */
export const createIfAbsent = async (
  kv: RawKv,
  key: string,
  value: string,
): Promise<boolean> => {
  // a store may answer undefined for an absent key
  const raw = (await kv.get<string>(key)) as string | null | undefined;
  if (raw !== null && raw !== undefined) return false;
  return kv.compareAndSet<string>(key, null, value);
};
