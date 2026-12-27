import { ConfigConflict, SecretUnavailable } from '../errors/encryption.errors';
import {
  checkKeyName,
  classify,
  hasLegacyShape,
  isSecretBearing,
  mayHoldLegacyCiphertext,
  orgMatches,
  recoveryFieldsFor,
  replacementProblem,
} from './secretKeys';
import {
  auditReplacedUnreadable,
  currentReplaceGrant,
} from './replaceUnreadable';

/** What the primitive needs of the key-value store: raw strings, and a compare-and-set that throws on error. */
export interface RawKv {
  get<T>(key: string): Promise<T | null>;
  compareAndSet<T>(key: string, expected: T | null, next: T): Promise<boolean>;
}

export interface Cipher {
  encrypt(text: string): string;
  decrypt(text: string): string;
}

/**
 * A stored record whose shape is not declared (endpoints, metrics collection, storage): callers read and spread its
 * fields freely, as they did before these keys went through updateConfig. One alias, so the opt-out is in one place.
 */
// eslint-disable-next-line @typescript-eslint/no-explicit-any
export type StoredConfig = Record<string, any>;

/** Returned by a mutator to leave the stored value as it is. */
export const NO_CHANGE: unique symbol = Symbol('NO_CHANGE');

export const CAS_MAX_ATTEMPTS = 10;
const CAS_BACKOFF_BASE_MS = 10;
const CAS_BACKOFF_CAP_MS = 500;

const CIPHERTEXT = /^[0-9a-f]+:[0-9a-f]*:[0-9a-f]+$/i;

/**
 * Decodes the bytes stored under a secret-bearing key. A value that is present and cannot be read raises
 * SecretUnavailable: never a default, an env fallback or an empty object.
 */
// T is the caller's declaration of the stored shape (a typed read, as JSON.parse is), so it is used once on purpose.
// eslint-disable-next-line @typescript-eslint/no-unnecessary-type-parameters
export const decodeStored = <T>(
  key: string,
  raw: string,
  cipher: Cipher,
  options: { allowLegacyPlaintext?: boolean } = {},
): T => {
  // Python's stores write the encrypted string JSON-quoted.
  let text = raw;
  if (text.startsWith('"') && text.endsWith('"')) {
    try {
      const unquoted: unknown = JSON.parse(text);
      if (typeof unquoted === 'string') text = unquoted;
    } catch {
      /* not a quoted string */
    }
  }
  if (!CIPHERTEXT.test(text)) {
    let parsed: unknown;
    let isJson = true;
    try {
      parsed = JSON.parse(text);
    } catch {
      isJson = false;
    }
    // Plain JSON under an encrypted key was not written by the cipher.
    if (isJson && typeof parsed !== 'string') {
      if (!(
        options.allowLegacyPlaintext && classify(key) === 'legacy-plaintext'
      )) {
        throw new SecretUnavailable('plaintext', key);
      }
      return parsed as T;
    }
    // Anything else goes to the cipher, which says why it cannot read it.
  }
  const decrypted = cipher.decrypt(text); // throws SecretUnavailable
  try {
    return JSON.parse(decrypted) as T;
  } catch {
    throw new SecretUnavailable('unknown_format', key);
  }
};

/** Reads a secret-bearing key: the decoded value and the raw bytes a write must be checked against. */
// T is the caller's declaration of the stored shape (a typed read, as JSON.parse is), so it is used once on purpose.
// eslint-disable-next-line @typescript-eslint/no-unnecessary-type-parameters
export const readConfig = async <T>(
  kv: Pick<RawKv, 'get'>,
  cipher: Cipher,
  key: string,
): Promise<{ value: T | null; raw: string | null }> => {
  checkKeyName(key);
  // A store may answer undefined for an absent key, so the declared type allows it.
  const raw = (await kv.get<string>(key)) as string | null | undefined; // uncached
  return decodeRead<T>(kv, cipher, key, raw ?? null);
};

// eslint-disable-next-line @typescript-eslint/no-unnecessary-type-parameters
const decodeRead = async <T>(
  kv: Pick<RawKv, 'get'>,
  cipher: Cipher,
  key: string,
  raw: string | null,
): Promise<{ value: T | null; raw: string | null }> => {
  if (raw === null) return { value: null, raw: null };
  if (raw === '') return { value: null, raw };
  if (!isSecretBearing(key))
    return { value: decodePlain(key, raw, cipher) as T, raw };
  if (classify(key) === 'legacy-plaintext') {
    // Released builds stored this key as plaintext. It stays readable until the startup re-encryption has run (it
    // records /migrations/legacy_plaintext_secret_reencrypt_v1); after that, plaintext here is refused like anywhere else.
    return {
      value: decodeStored<T>(key, raw, cipher, {
        allowLegacyPlaintext: !(await legacyReencryptDone(kv, cipher)),
      }),
      raw,
    };
  }
  return { value: decodeStored<T>(key, raw, cipher), raw };
};

/**
 * readConfig for a save route that merges the stored value into a new one. An unreadable value raises SecretUnavailable
 * (503) as readConfig does, except under an explicit replacement (the request's grant, see replaceUnreadable.ts) of a
 * key whose secret fields RECOVERY_SECRET_FIELDS lists: the stored value is then taken as absent (`value: null`), so the
 * route builds the whole new value from the request alone. Its write must go through updateConfig, which checks that
 * every secret field is fresh and writes once against the unreadable bytes. `raw` is null here on purpose: use
 * updateConfig, not compareAndSetConfig, to write.
 */
// eslint-disable-next-line @typescript-eslint/no-unnecessary-type-parameters
export const readConfigForSave = async <T>(
  kv: Pick<RawKv, 'get'>,
  cipher: Cipher,
  key: string,
): Promise<{ value: T | null; raw: string | null }> => {
  try {
    return await readConfig<T>(kv, cipher, key);
  } catch (error) {
    const grant = currentReplaceGrant();
    if (
      error instanceof SecretUnavailable &&
      grant &&
      recoveryFieldsFor(key) !== undefined &&
      orgMatches(key, grant.orgId)
    )
      return { value: null, raw: null };
    throw error;
  }
};

/** The marker Python's startup re-encryption leaves under /migrations/ (an encrypted `{"done": true, ...}`). */
export const LEGACY_REENCRYPT_FLAG =
  '/migrations/legacy_plaintext_secret_reencrypt_v1';

const legacyReencryptDone = async (
  kv: Pick<RawKv, 'get'>,
  cipher: Cipher,
): Promise<boolean> => {
  // The marker is plain (it is under /migrations/); one an earlier release wrote encrypted is still read. An unreadable
  // marker raises (fail closed); a readable one says whether the migration finished.
  const { value: marker } = await readConfig<{ done?: unknown } | null>(
    kv,
    cipher,
    LEGACY_REENCRYPT_FLAG,
  );
  return marker?.done === true;
};

/**
 * A key the stores do not encrypt (endpoints, storage, deployment, `/migrations/` flags, ...) holds plain JSON,
 * possibly JSON-quoted by Python; text that is not JSON is returned as stored. Only a migration flag an earlier release
 * wrote encrypted (LEGACY_ENCRYPTED_PLAIN) is read through the cipher, when it decrypts to that key's shape, and is not rewritten, so a rollback
 * still reads it. Ciphertext under any other plain key stays ciphertext
 * text: a store writer who copies a secret there never gets it decrypted (Python's read_legacy_encrypted_plain is the
 * same rule).
 */
const decodePlain = (key: string, raw: string, cipher: Cipher): unknown => {
  const mayDecrypt = mayHoldLegacyCiphertext(key);
  let text = raw;
  try {
    const parsed: unknown = JSON.parse(raw);
    if (typeof parsed !== 'string') return parsed;
    text = parsed;
  } catch {
    /* not JSON: bare text */
  }
  if (!CIPHERTEXT.test(text)) {
    if (text !== raw) {
      // JSON-quoted (Python): the inner text is the value when it is JSON itself, else the string
      try {
        return JSON.parse(text) as unknown;
      } catch {
        return text;
      }
    }
    // Bare text that is neither JSON nor ciphertext is not what any writer stores: unreadable, never an empty value
    // a read-modify-write could build over.
    throw new SecretUnavailable('unknown_format', key);
  }
  // Ciphertext copied under a plain key stays ciphertext text; only an allowlisted legacy family is decrypted.
  if (!mayDecrypt) return text;
  try {
    const flag: unknown = JSON.parse(cipher.decrypt(text)); // may raise SecretUnavailable: fail closed
    // Ciphertext that decrypts but is not a flag was copied here from another key: never answered as plaintext.
    return hasLegacyShape(key, flag) ? flag : text;
  } catch (error) {
    if (error instanceof SecretUnavailable)
      throw error.key ? error : new SecretUnavailable(error.reason, key);
    throw new SecretUnavailable('unknown_format', key);
  }
};

const encodeFor = (key: string, cipher: Cipher, value: unknown): string =>
  isSecretBearing(key)
    ? cipher.encrypt(JSON.stringify(value))
    : JSON.stringify(value);

/**
 * The one way to change a secret-bearing key: read the stored bytes uncached (raising when they cannot be decrypted),
 * apply `fn`, and write only if the bytes are still the ones read. A lost race is retried a few times, then
 * ConfigConflict (409). A store failure throws as itself.
 */
export const updateConfig = async <T>(
  kv: RawKv,
  cipher: Cipher,
  key: string,
  fn: (
    current: T | null,
    // the key is there, also where it holds nothing to give as `current` (empty text, an encrypted null)
    present: boolean,
  ) => T | typeof NO_CHANGE | Promise<T | typeof NO_CHANGE>,
  options: { maxAttempts?: number } = {},
): Promise<void> => {
  checkKeyName(key);
  const attempts = options.maxAttempts ?? CAS_MAX_ATTEMPTS;
  for (let attempt = 0; attempt < attempts; attempt++) {
    let value: T | null;
    let raw: string | null;
    let unreadable: SecretUnavailable | undefined;
    // uncached; a store may answer undefined for an absent key
    const read =
      ((await kv.get<string>(key)) as string | null | undefined) ?? null;
    try {
      ({ value, raw } = await decodeRead<T>(kv, cipher, key, read));
    } catch (error) {
      if (!(error instanceof SecretUnavailable)) throw error;
      // Only an explicit, granted replacement of a key that lists its secret fields, by an admin of the org the key
      // belongs to, goes on; the rest is a 503.
      const grant = currentReplaceGrant();
      if (
        !grant ||
        recoveryFieldsFor(key) === undefined ||
        !orgMatches(key, grant.orgId)
      )
        throw error;
      // The swap is checked against the exact bytes that failed to read: a value saved since (by this process or one
      // holding another key) no longer matches them, so it is a 409, never replaced.
      if (read === null) throw new ConfigConflict(key);
      raw = read;
      value = null;
      unreadable = error;
    }
    const next = await fn(
      value === null ? null : structuredClone(value),
      read !== null,
    );
    if (unreadable) {
      const grant = currentReplaceGrant();
      if (
        next === NO_CHANGE ||
        !grant ||
        replacementProblem(key, next) !== null
      )
        throw unreadable;
      // One attempt: a concurrent change is a 409, never retried into an overwrite.
      await compareAndSetConfig(kv, cipher, key, raw, next);
      auditReplacedUnreadable(key, grant);
      return;
    }
    if (next === NO_CHANGE) return;
    const written = await kv.compareAndSet<string>(
      key,
      raw,
      encodeFor(key, cipher, next),
    );
    if (written) return;
    // Full-jitter exponential backoff: losers of one race spread out instead of colliding again in step.
    const backoff = Math.min(
      CAS_BACKOFF_CAP_MS,
      CAS_BACKOFF_BASE_MS * 2 ** attempt,
    );
    await new Promise((resolve) =>
      setTimeout(resolve, Math.random() * backoff),
    );
  }
  throw new ConfigConflict(key);
};

/**
 * Replaces the value under a key with `value` (the replace form of updateConfig): the stored bytes are read first, an
 * unreadable value raises SecretUnavailable, and the write is a compare-and-set against what was read (on absent for
 * a first create). Use updateConfig when the new value depends on the old one.
 */
export const replaceConfig = (
  kv: RawKv,
  cipher: Cipher,
  key: string,
  value: unknown,
  options: { maxAttempts?: number } = {},
): Promise<void> =>
  updateConfig<unknown>(kv, cipher, key, () => value, options);

/**
 * The compare-and-set half of updateConfig, for a caller that already holds the bytes it read and decided on (and
 * decrypted, so an unreadable value raised there): the value is written only if the stored bytes are still those.
 * A lost race is a ConfigConflict (409), never a silent overwrite.
 */
export const compareAndSetConfig = async (
  kv: RawKv,
  cipher: Cipher,
  key: string,
  expectedRaw: string | null | undefined,
  value: unknown,
): Promise<void> => {
  checkKeyName(key);
  const written = await kv.compareAndSet<string>(
    key,
    expectedRaw ?? null,
    encodeFor(key, cipher, value),
  );
  if (!written) throw new ConfigConflict(key);
};

/** For a key the stores do not encrypt (see secretKeys.ts): the cipher is never used, and using it is a bug. */
export const NO_CIPHER: Cipher = {
  encrypt: () => {
    throw new Error('this key is not encrypted');
  },
  decrypt: () => {
    throw new Error('this key is not encrypted');
  },
};
