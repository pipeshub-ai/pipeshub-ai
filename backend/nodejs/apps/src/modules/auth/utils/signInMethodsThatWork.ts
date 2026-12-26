import { BaseError, withCause } from '../../../libs/errors/base.error';
import { ServiceUnavailableError } from '../../../libs/errors/http.errors';
import { ConfigStoreUnavailable } from '../../../libs/errors/encryption.errors';
import {
  isClientSafeError,
  markClientSafe,
} from '../../../libs/errors/reader-friendly';
import type { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { isSmtpReady } from '../../mail/utils/smtp-configured';
import { AuthMethodType } from '../types/auth-method';

export interface SignInSettings {
  /** The mail settings, as they are or as they would be after the change being judged. */
  mail(): Promise<Record<string, unknown> | null>;
  provider(
    method: 'google' | 'microsoft' | 'samlSso',
  ): Promise<Record<string, unknown>>;
}

const SETTINGS_OF: Record<string, string> = {
  [AuthMethodType.OTP]: 'mail',
  [AuthMethodType.GOOGLE]: 'Google sign-in',
  [AuthMethodType.MICROSOFT]: 'Microsoft sign-in',
  [AuthMethodType.AZURE_AD]: 'Azure AD sign-in',
  [AuthMethodType.SAML_SSO]: 'SAML sign-in',
};

/** Why one of these checks' 503 may be shown as it is: it can hold a name people chose ("Redis Fans"). */
const CHECK_FAILED = 'sign_in_check_failed';

/**
 * A copy of the error with words saying where it happened in front, its class, status and code kept. A copy because
 * the store may hand the same error to several readers.
 */
export function withContext(error: unknown, context: string): unknown {
  if (!(error instanceof BaseError)) return error;
  const copy = Object.create(
    Object.getPrototypeOf(error) as object,
    Object.getOwnPropertyDescriptors(error),
  ) as BaseError;
  const own = (value: unknown): PropertyDescriptor => ({
    value,
    writable: true,
    configurable: true,
  });
  Object.defineProperties(copy, {
    message: own(`${context}: ${error.message}`),
    stack: own(error.stack),
    ...(error.statusCode === 503 && {
      metadata: own({ ...error.metadata, reasonCode: CHECK_FAILED }),
    }),
  });
  return isClientSafeError(error) ? markClientSafe(copy) : copy;
}

/**
 * The settings store for these checks: what it raises of its own (a refused connection) is the retryable 503, never a
 * 500, and never carries the store's address to the caller.
 */
export const readingFailsClosed = (
  store: KeyValueStoreService,
): KeyValueStoreService =>
  ({
    get: async <T>(key: string): Promise<T | null> => {
      try {
        return await store.get<T>(key);
      } catch (error) {
        if (error instanceof BaseError) throw error;
        throw new ConfigStoreUnavailable(key, { cause: error });
      }
    },
  }) as unknown as KeyValueStoreService;

/**
 * Runs a check that decides whether a change may be made. A failure underneath it (the database, a repository) is the
 * retryable 503 with nothing changed, never a 500; a refusal the check makes itself is left as it is.
 */
export async function judgingFailsClosed<T>(
  check: () => Promise<T>,
): Promise<T> {
  try {
    return await check();
  } catch (error) {
    if (error instanceof BaseError && error.statusCode !== 500) throw error;
    throw withCause(
      markClientSafe(
        new ServiceUnavailableError(
          "The sign-in settings can't be read just now, so nothing was changed. Please try again in a moment.",
          { reasonCode: CHECK_FAILED },
        ),
      ),
      error,
    );
  }
}

/**
 * Whether one of `methods` works. One known to work settles it, whatever the order. A setting that can't be read
 * raises, naming the method, only when no other works: an outage is never taken for "not set up".
 */
export async function anyMethodWorks<Method extends string>(
  methods: readonly Method[],
  works: (method: Method) => Promise<boolean>,
): Promise<boolean> {
  let unread: { method: Method; error: unknown } | undefined;
  for (const method of methods) {
    try {
      if (await works(method)) return true;
    } catch (error) {
      unread ??= { method, error };
    }
  }
  if (unread === undefined) return false;
  throw withContext(
    unread.error,
    `The ${SETTINGS_OF[unread.method] ?? unread.method} settings can't be read and no other method is known to work`,
  );
}

/** Whether every step of a policy has a method that would really sign someone in with these settings. */
export async function everyStepPassable(
  steps: readonly { allowedMethods: readonly { type: string }[] }[],
  settings: SignInSettings,
): Promise<boolean> {
  const works: Record<string, () => Promise<boolean>> = {
    [AuthMethodType.OTP]: async () => isSmtpReady(await settings.mail()),
    [AuthMethodType.GOOGLE]: async () =>
      Boolean((await settings.provider('google')).clientId),
    [AuthMethodType.MICROSOFT]: async () =>
      Boolean((await settings.provider('microsoft')).clientId),
    [AuthMethodType.SAML_SSO]: async () =>
      Boolean((await settings.provider('samlSso')).entryPoint),
  };
  const password: string = AuthMethodType.PASSWORD;
  let unread: { error: unknown } | undefined;
  for (const { allowedMethods } of steps) {
    // A password needs no settings: nothing is read, so a slow store does not hold up a save that has its turn.
    if (allowedMethods.some((method) => method.type === password)) continue;
    try {
      const passable = await anyMethodWorks(
        allowedMethods.map((method) => method.type),
        async (type) => (await works[type]?.()) ?? false,
      );
      // Certain, so whatever another step could not read doesn't matter.
      if (!passable) return false;
    } catch (error) {
      unread ??= { error };
    }
  }
  if (unread !== undefined) throw unread.error;
  return true;
}
