import { BaseError, ErrorMetadata } from './base.error';
import { markClientSafe } from './reader-friendly';

export class EncryptionError extends BaseError {
  constructor(
    code: string,
    message: string,
    statusCode = 500,
    metadata?: ErrorMetadata,
  ) {
    super(`ENCRYPTION_${code}`, message, statusCode, metadata);
  }
}

export class KeyGenerationError extends EncryptionError {
  constructor(message: string, metadata?: ErrorMetadata) {
    super('KEY_GENERATION_ERROR', message, 500, metadata);
  }
}

export class DecryptionError extends EncryptionError {
  constructor(message: string, metadata?: ErrorMetadata) {
    super('DECRYPTION_ERROR', message, 400, metadata);
  }
}

export class EncryptionKeyError extends EncryptionError {
  constructor(message: string, metadata?: ErrorMetadata) {
    super('KEY_ERROR', message, 500, metadata);
  }
}

export class InvalidKeyFormatError extends EncryptionError {
  constructor(message: string, metadata?: ErrorMetadata) {
    super('INVALID_KEY_FORMAT', message, 400, metadata);
  }
}

export class AlgorithmError extends EncryptionError {
  constructor(message: string, metadata?: ErrorMetadata) {
    super('ALGORITHM_ERROR', message, 500, metadata);
  }
}

export class InvalidInputError extends EncryptionError {
  constructor(message: string, metadata?: ErrorMetadata) {
    super('INVALID_INPUT', message, 400, metadata);
  }
}

export class PaddingError extends EncryptionError {
  constructor(message: string, metadata?: ErrorMetadata) {
    super('PADDING_ERROR', message, 400, metadata);
  }
}

export class KeyExpirationError extends EncryptionError {
  constructor(message: string, metadata?: ErrorMetadata) {
    super('KEY_EXPIRED', message, 401, metadata);
  }
}

export type SecretUnavailableReason =
  'tag_failure' | 'unknown_format' | 'plaintext' | 'upstream';

export const CONFIG_UNREADABLE = 'CONFIG_UNREADABLE';

/**
 * A stored secret is present but cannot be read (wrong key, damaged or unknown
 * format). Not the same as "no value": a caller that reads it as absent writes a
 * default over the real one. Readers re-throw it whatever default they hold, and
 * the error middleware answers 503 CONFIG_UNREADABLE. Carries no ciphertext or
 * plaintext.
 */
export class SecretUnavailable extends BaseError {
  public readonly reason: SecretUnavailableReason;

  constructor(
    reason: SecretUnavailableReason,
    public readonly key?: string,
  ) {
    super(
      CONFIG_UNREADABLE,
      'Stored configuration cannot be read. Nothing was changed. Check that SECRET_KEY matches the one the data was written with.',
      503,
      { reason },
    );
    this.reason = reason;
    markClientSafe(this);
  }
}

export const CONFIG_STORE_UNAVAILABLE = 'CONFIG_STORE_UNAVAILABLE';

/**
 * The settings store (Redis, etcd or Postgres) could not be reached, or did not answer within the bounded time (503).
 * Never a 500 and never an empty answer: the request may simply be retried. A write that ended this way is not
 * confirmed. The store's own error is the `cause`; it is never in the message.
 */
export class ConfigStoreUnavailable extends BaseError {
  constructor(
    public readonly key?: string,
    options?: { cause?: unknown; timedOut?: boolean },
  ) {
    super(
      CONFIG_STORE_UNAVAILABLE,
      "The settings store couldn't be reached. Please try again in a moment.",
      503,
      { reason: options?.timedOut ? 'timeout' : 'unreachable' },
    );
    if (options?.cause !== undefined)
      (this as { cause?: unknown }).cause = options.cause;
    markClientSafe(this);
  }
}

export const CONFIG_CONFLICT = 'CONFIG_CONFLICT';

/** A read-modify-write lost to a concurrent writer on every attempt. Nothing was written (409). */
export class ConfigConflict extends BaseError {
  constructor(public readonly key?: string) {
    super(
      CONFIG_CONFLICT,
      'The configuration was changed by someone else. Nothing was changed; try again.',
      409,
    );
    markClientSafe(this);
  }
}

/** set() was asked to overwrite a secret-bearing key. Use updateConfig(key, fn). */
export class PlainWriteRefused extends Error {
  constructor(public readonly key: string) {
    super(
      'A secret-bearing key cannot be overwritten with set(); use updateConfig',
    );
    this.name = 'PlainWriteRefused';
  }
}
