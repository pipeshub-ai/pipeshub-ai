import crypto from 'crypto';
import {
  DecryptionError,
  EncryptionError,
  EncryptionKeyError,
  SecretUnavailable,
} from '../errors/encryption.errors';
import { Logger } from '../services/logger.service';
import { cipherRing, secretKeyRing } from './secret-key-ring';

const AUTH_TAG_BYTES = 16;

const logger = Logger.getInstance({
  service: 'Encryption Service',
});

export class EncryptionService {
  private static instance: EncryptionService | undefined;
  private algorithm: string;
  private secretKey: string;
  /** Every key `decrypt` tries, the writer's first (ADR-KEY-01). */
  private readKeys: readonly string[];

  private constructor(
    algorithm: string,
    secretKey: string,
    readKeys: readonly string[] = [secretKey],
  ) {
    this.algorithm = algorithm;
    this.secretKey = secretKey;
    this.readKeys = readKeys;
  }

  /**
   * The platform cipher. Given the deployment's own key it also reads under
   * the ring's other key (`SECRET_KEY_PREVIOUS` or `SECRET_KEY_NEXT`), so a
   * value written before or after a key switch still opens; it writes only
   * under `secretKey`.
   */
  static getInstance(algorithm: string, secretKey: string): EncryptionService {
    if (!secretKey) {
      // A caller that has no key yet (a start-up step built with a partial configuration) must not fix the
      // process-wide cipher to "no key": the first call that has one would then get this instance for good.
      // The instance it gets only says so when it is used; nothing is cached and a keyed one is never replaced.
      return (
        EncryptionService.instance ?? new EncryptionService(algorithm, '', [])
      );
    }
    if (!EncryptionService.instance) {
      const keys = platformReadKeys(secretKey);
      // Given the old SHA-256 key of the deployment's secret, it still writes under the HKDF one (SEC-D-05).
      EncryptionService.instance = new EncryptionService(
        algorithm,
        keys[0] as string,
        keys,
      );
    }
    return EncryptionService.instance;
  }

  /**
   * A cipher for one key (a vault data key), apart from the process-wide
   * instance: `getInstance` answers the first key it was ever given.
   */
  static withKey(algorithm: string, secretKey: string): EncryptionService {
    return new EncryptionService(algorithm, secretKey);
  }

  /** A cipher over a ring of keys: the first writes, every one reads (ADR-KEY-01). */
  static withRing(
    algorithm: string,
    keys: readonly [string, ...string[]],
  ): EncryptionService {
    return new EncryptionService(algorithm, keys[0], keys);
  }

  private assertKey(): void {
    if (this.readKeys.length === 0) {
      throw new EncryptionKeyError(
        'No encryption key: this cipher was built without one, so it can neither encrypt nor decrypt',
      );
    }
  }

  public encrypt(text: string): string {
    this.assertKey();
    try {
      // Recommended IV length for GCM is 12 bytes
      const iv = crypto.randomBytes(12);
      const cipher = crypto.createCipheriv(
        this.algorithm,
        Buffer.from(this.secretKey, 'hex'),
        iv,
      ) as crypto.CipherGCM;
      const encrypted = Buffer.concat([
        cipher.update(text, 'utf8'),
        cipher.final(),
      ]);
      // Get the authentication tag from GCM
      const authTag = cipher.getAuthTag();

      // Return the encrypted string as "iv:ciphertext:authTag"
      return (
        iv.toString('hex') +
        ':' +
        encrypted.toString('hex') +
        ':' +
        authTag.toString('hex')
      );
    } catch (error: any) {
      logger.error('Encryption failed', error.message);
      throw new EncryptionError('Encryption failed', error.message);
    }
  }

  public decrypt(encryptedText: string | null | undefined): string {
    return this.decryptDetailed(encryptedText).plaintext;
  }

  /** The plaintext, and whether the writer's key opened it (false: the ring's other key did). */
  public decryptDetailed(encryptedText: string | null | undefined): {
    plaintext: string;
    current: boolean;
  } {
    this.assertKey();
    if (encryptedText === null || encryptedText === undefined) {
      throw new DecryptionError(
        'Decryption failed, could be due to null or undefined encrypted text',
      );
    }

    try {
      // For AES-256-GCM, expect format "iv:ciphertext:authTag"
      const textParts = encryptedText.split(':');
      if (textParts.length !== 3) {
        throw new SecretUnavailable('unknown_format');
      }
      const iv = Buffer.from(textParts[0] as string, 'hex');
      const encryptedData = Buffer.from(textParts[1] as string, 'hex');
      const authTag = Buffer.from(textParts[2] as string, 'hex');
      // The cipher always writes a full tag; any other length is not one of its values.
      if (authTag.length !== AUTH_TAG_BYTES) {
        throw new SecretUnavailable('unknown_format');
      }

      let failure: unknown;
      for (const [index, key] of this.readKeys.entries()) {
        try {
          const decipher = crypto.createDecipheriv(
            this.algorithm,
            Buffer.from(key, 'hex'),
            iv,
          ) as crypto.DecipherGCM;
          // GCM authenticates: a value sealed under another key fails here, never decrypts to garbage.
          decipher.setAuthTag(authTag);
          const decrypted = Buffer.concat([
            decipher.update(encryptedData),
            decipher.final(),
          ]);
          return {
            plaintext: decrypted.toString('utf8'),
            current: index === 0,
          };
        } catch (error) {
          failure = error;
        }
      }
      throw failure;
    } catch (exception: any) {
      if (exception instanceof SecretUnavailable) {
        throw exception;
      }
      // GCM authentication fails in decipher.final(); anything else (bad hex, bad
      // lengths) is a value this cipher did not write.
      throw new SecretUnavailable(
        /unable to authenticate/i.test(String(exception?.message))
          ? 'tag_failure'
          : 'unknown_format',
      );
    }
  }
}

/**
 * The ring's cipher keys, the writer's first, when `secretKey` is the
 * deployment's own (its HKDF key, or the SHA-256 key a caller from before
 * SEC-D-05 derives); any other key reads alone.
 */
function platformReadKeys(secretKey: string): readonly string[] {
  let ring: string[];
  try {
    ring = cipherRing(secretKeyRing());
  } catch {
    // No usable ring here; the caller's key was not derived from it.
    return [secretKey];
  }
  return ring.slice(0, 2).includes(secretKey) ? ring : [secretKey];
}
