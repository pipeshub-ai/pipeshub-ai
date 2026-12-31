import { AsyncLocalStorage } from 'async_hooks';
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
import {
  withoutRemovedSignInMethods,
  type StoredAuthStep,
} from './removedSignInMethods';

export interface SignInSettings {
  /** The mail settings, as they are or as they would be after the change being judged. */
  mail(): Promise<Record<string, unknown> | null>;
  provider(
    method: 'google' | 'microsoft' | 'samlSso',
  ): Promise<Record<string, unknown>>;
  /** Whether an administrator who can sign in has a password. */
  adminHasPassword(): Promise<boolean>;
}

const SETTINGS_OF: Record<string, string> = {
  [AuthMethodType.PASSWORD]: 'password sign-in',
  [AuthMethodType.OTP]: 'mail',
  [AuthMethodType.GOOGLE]: 'Google sign-in',
  [AuthMethodType.MICROSOFT]: 'Microsoft sign-in',
  [AuthMethodType.AZURE_AD]: 'Azure AD sign-in',
  [AuthMethodType.SAML_SSO]: 'SAML sign-in',
};

/** Why one of these checks' 503 may be shown as it is: it can hold a name people chose ("Redis Fans"). */
export const CHECK_FAILED = 'sign_in_check_failed';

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
 * How long one check may take, however many reads it makes: it holds up every other sign-in change meanwhile. Each
 * read has its own limit, which does not bound their sum, nor an answer that only trickles in.
 */
export const SIGN_IN_CHECK_LIMIT = { ms: 9_000 };

const timeLeft = (): number =>
  Math.max(
    0,
    Math.min(
      SIGN_IN_CHECK_LIMIT.ms,
      (turnDeadline.getStore() ?? Number.POSITIVE_INFINITY) - Date.now(),
    ),
  );

/** By when a change holding its turn must have done its reading. */
const turnDeadline = new AsyncLocalStorage<number>();

/**
 * Runs `change` under one limit for all it reads, its checks and its other reads alike: whoever waits behind it gets
 * the turn before giving up.
 */
export const underOneLimit = <T>(change: () => Promise<T>): Promise<T> =>
  turnDeadline.run(Date.now() + SIGN_IN_CHECK_LIMIT.ms, change);

/** Whether this runs inside a change that holds its turn. */
export const inSignInTurn = (): boolean =>
  turnDeadline.getStore() !== undefined;

/**
 * `store` whose reads end within the limit, for what a change reads between its check and its write. Writes are never
 * given up on: one abandoned could still land, over a later change.
 */
export const readingWithLimit = <Store extends object>(store: Store): Store =>
  new Proxy(store, {
    get: (target, property) => {
      const value = Reflect.get(target, property) as unknown;
      if (typeof value !== 'function') return value;
      const call = value.bind(target) as (...args: unknown[]) => unknown;
      return property === 'get'
        ? (...args: unknown[]) =>
            judgingFailsClosed(async () => await call(...args))
        : call;
    },
  });

/**
 * Runs a check that decides whether a change may be made. A failure underneath it (the database, a repository), or no
 * answer within the limit, is the retryable 503 with nothing changed, never a 500; a refusal the check makes itself is
 * left as it is. `check` only reads: one that runs on past the limit must have nothing left to do.
 */
export async function judgingFailsClosed<T>(
  check: (tooLate: () => boolean) => Promise<T>,
): Promise<T> {
  let late = false;
  let timer: NodeJS.Timeout | undefined;
  try {
    return await Promise.race([
      check(() => late),
      new Promise<never>((_resolve, reject) => {
        timer = setTimeout(() => {
          late = true;
          reject(new Error('the sign-in check was not finished in time'));
        }, timeLeft());
      }),
    ]);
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
  } finally {
    clearTimeout(timer);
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

const filled = (value: unknown): boolean =>
  typeof value === 'string' ? value.trim() !== '' : Boolean(value);

/** Whether one of two checks answers yes. One that fails raises only when the other does not say yes. */
export async function eitherWorks(
  first: () => Promise<boolean>,
  second: () => Promise<boolean>,
): Promise<boolean> {
  let unread: { error: unknown } | undefined;
  try {
    if (await first()) return true;
  } catch (error) {
    unread = { error };
  }
  if (await second()) return true;
  if (unread !== undefined) throw unread.error;
  return false;
}

/** Whether every step of a policy has a method that would really sign someone in with these settings. */
export async function everyStepPassable(
  steps: readonly { allowedMethods: readonly { type: string }[] }[],
  settings: SignInSettings,
): Promise<boolean> {
  const works: Record<string, () => Promise<boolean>> = {
    // With mail working, anyone without a password can be sent a link to set one.
    [AuthMethodType.PASSWORD]: () =>
      eitherWorks(
        async () => isSmtpReady(await settings.mail()),
        () => settings.adminHasPassword(),
      ),
    [AuthMethodType.OTP]: async () => isSmtpReady(await settings.mail()),
    [AuthMethodType.GOOGLE]: async () =>
      filled((await settings.provider('google')).clientId),
    [AuthMethodType.MICROSOFT]: async () =>
      filled((await settings.provider('microsoft')).clientId),
    [AuthMethodType.SAML_SSO]: async () =>
      filled((await settings.provider('samlSso')).entryPoint),
  };
  let unread: { error: unknown } | undefined;
  const password: string = AuthMethodType.PASSWORD;
  for (const { allowedMethods } of steps) {
    // An administrator with a password settles a step that allows one: no settings are read, so a slow store does not
    // hold up a save that has its turn. Without one, or when that can't be asked, every method is judged below.
    if (
      allowedMethods.some((method) => method.type === password) &&
      (await settings.adminHasPassword().catch(() => false))
    ) {
      continue;
    }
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

/**
 * A policy as sign-in reads it. A step that lost a method the edition holds back, and has no working one left, offers
 * password instead (or is dropped when another step already asks for it), only for as long as that is so: nothing is
 * stored.
 */
export async function signInStepsNow(
  stored: Parameters<typeof withoutRemovedSignInMethods>[0],
  unavailable: readonly string[],
  settings: SignInSettings,
): Promise<StoredAuthStep[]> {
  const { steps, heldSteps } = withoutRemovedSignInMethods(stored, unavailable);
  const password: string = AuthMethodType.PASSWORD;
  const kept: StoredAuthStep[] = [];
  for (const step of steps) {
    const hasPassword = step.allowedMethods.some((m) => m.type === password);
    if (
      !hasPassword &&
      heldSteps.includes(step) &&
      !(await everyStepPassable([step], settings))
    ) {
      const asked = steps.some((s) =>
        s.allowedMethods.some((m) => m.type === password),
      );
      if (asked) continue;
      step.allowedMethods.push({ type: password });
    }
    kept.push({ ...step, order: kept.length + 1 });
  }
  return kept;
}
