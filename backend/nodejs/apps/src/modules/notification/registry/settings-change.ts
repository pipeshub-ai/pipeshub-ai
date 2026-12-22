import { isDeepStrictEqual } from 'util';
import { EncryptionService } from '../../../libs/encryptor/encryptor';
import type { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { loadConfigurationManagerConfig } from '../../configuration_manager/config/config';

const SEALED = /^[0-9a-f]+:[0-9a-f]*:[0-9a-f]{32}$/;

/** A stored setting with every encrypted or JSON-encoded part opened: encryption differs on every write. */
function opened(value: unknown, field = false): unknown {
  if (Array.isArray(value)) return value.map((part) => opened(part, true));
  if (value && typeof value === 'object') {
    // A write time changes on every save and is not a setting.
    return Object.fromEntries(
      Object.entries(value)
        .filter(([name]) => name !== 'updatedAt')
        .map(([name, part]) => [name, opened(part, true)]),
    );
  }
  if (typeof value !== 'string') return value;
  if (SEALED.test(value)) {
    const { algorithm, secretKey } = loadConfigurationManagerConfig();
    return opened(
      EncryptionService.getInstance(algorithm, secretKey).decrypt(value),
      field,
    );
  }
  if (!/^\s*[[{]/.test(value)) return value;
  let parsed: unknown;
  try {
    parsed = JSON.parse(value);
  } catch (error) {
    // A field may be a password or name that only starts like JSON; a whole document that will not parse is unreadable.
    if (field) return value;
    throw error;
  }
  return opened(parsed, field);
}

async function read(
  kv: Pick<KeyValueStoreService, 'get'>,
  path: string,
): Promise<{ value: unknown } | null> {
  try {
    return { value: opened(await kv.get<string>(path)) };
  } catch {
    return null;
  }
}

/**
 * Call before a settings write; the answer, asked after it, says whether the stored setting differs, so a save
 * that changes nothing sends no notice. A setting that cannot be read counts as changed.
 */
export async function watchSetting(
  kv: Pick<KeyValueStoreService, 'get'>,
  path: string,
): Promise<() => Promise<boolean>> {
  const before = await read(kv, path);
  return async () => {
    const after = await read(kv, path);
    return !before || !after || !isDeepStrictEqual(before.value, after.value);
  };
}

/** Whether two sign-in policies differ in their steps or the methods each step allows. */
export function signInStepsDiffer(
  before:
    | ReadonlyArray<{
        order: number;
        allowedMethods: ReadonlyArray<{ type: string }>;
      }>
    | undefined,
  after:
    | ReadonlyArray<{
        order: number;
        allowedMethods: ReadonlyArray<{ type: string }>;
      }>
    | undefined,
): boolean {
  const plain = (steps: typeof before): unknown =>
    steps
      ?.map((s) => [s.order, s.allowedMethods.map((m) => m.type).sort()])
      .sort();
  return !before || !isDeepStrictEqual(plain(before), plain(after));
}
