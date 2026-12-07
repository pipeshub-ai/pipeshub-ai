// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import axios from 'axios';
import { randomUUID } from 'crypto';
import { z } from 'zod';
import {
  BadGatewayError,
  BadRequestError,
  ConflictError,
  HttpError,
  NotFoundError,
} from '../../../libs/errors/http.errors';
import type { EncryptionService } from '../../../libs/encryptor/encryptor';
import type { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { emailCheck } from '../../../libs/utils/zod-formats';
import { configPaths } from '../../../modules/configuration_manager/paths/paths';
import { PUBLIC_URL_ENV } from './license-binding';
import { upgradeGraceEndsAt } from './license-notice';
import { MAX_LICENSE_SEATS } from './license-policy';
import {
  LICENSE_FILES_KEY,
  licenseStatus,
  type LicenseStore,
} from './license.service';
import { webOrigin } from './license.types';

/**
 * The procurement site's server-to-server API. Nothing is sent to it unless
 * an admin presses Start trial or Buy on the licence page.
 */
export const PROCUREMENT_API_URL_ENV = 'PROCUREMENT_API_URL';
export const DEFAULT_PROCUREMENT_API_URL = 'https://procurement.pipeshub.com';
/** This install's identifier for the procurement site, made once. */
export const INSTALL_ID_KEY = '/services/licence/installId';
/** The checkout this install started last: `{ claimToken, startedAt }`. The token is the only proof the key is ours to claim. */
export const CHECKOUT_KEY = '/services/licence/checkout';

const TIMEOUT_MS = 15_000;
const MAX_ID_LENGTH = 255;

/** Why the call failed, for the page to word: procurement's own reasons, plus these. */
export const UNREACHABLE = 'unreachable';
export const NO_ADDRESS = 'no_address';
export const NO_CHECKOUT = 'no_checkout';
export const INSTALL_LICENSED = 'install_licensed';

/** The statuses procurement refuses with that mean something to the admin; anything else is a failure of the site. */
const PASSED_ON = new Set([400, 404, 409, 422, 429]);

const reasonPattern = /^[a-z][a-z0-9_]{1,63}$/;

/**
 * POSTs to `/api/install/v1/<path>`; a refusal keeps procurement's reason and plain-language message.
 * Through the default axios instance, so each call writes its `upstream.call.end`; it never resends a POST.
 */
async function call(path: string, body: unknown): Promise<unknown> {
  const configured = process.env[PROCUREMENT_API_URL_ENV]?.trim() ?? '';
  const base = (
    configured === '' ? DEFAULT_PROCUREMENT_API_URL : configured
  ).replace(/\/+$/, '');
  let response: { status: number };
  let answer: unknown;
  try {
    const reply = await axios.post<unknown>(
      `${base}/api/install/v1/${path}`,
      body,
      {
        signal: AbortSignal.timeout(TIMEOUT_MS),
        // A redirect is answered as its 3xx, which is not passed on: never followed.
        maxRedirects: 0,
        validateStatus: () => true,
      },
    );
    response = reply;
    answer = reply.data ?? null;
  } catch {
    throw new BadGatewayError(
      'The license site could not be reached from this server. Get a key on the website instead and paste it here.',
      { reasonCode: UNREACHABLE },
    );
  }
  const ok = response.status >= 200 && response.status < 300;
  if (ok && answer !== null && typeof answer === 'object') {
    return answer;
  }
  const { reason, message } = (answer ?? {}) as {
    reason?: unknown;
    message?: unknown;
  };
  if (!PASSED_ON.has(response.status)) {
    throw new BadGatewayError(
      'The license site could not complete the request. Try again in a few minutes.',
      { reasonCode: UNREACHABLE },
    );
  }
  throw new HttpError(
    'PROCUREMENT_REFUSED',
    typeof message === 'string' && message !== ''
      ? message.slice(0, 500)
      : 'The license site refused the request.',
    response.status,
    typeof reason === 'string' && reasonPattern.test(reason)
      ? { reasonCode: reason }
      : undefined,
  );
}

/** The address users open: keys are issued for it, and Stripe returns there. */
function installUrl(): string {
  const origin = webOrigin(process.env[PUBLIC_URL_ENV]);
  if (origin === null) {
    throw new BadRequestError(
      'Set FRONTEND_PUBLIC_URL to the web address your users open, then restart, before starting a trial or buying.',
      { reasonCode: NO_ADDRESS },
    );
  }
  return origin;
}

/** An answer from the site this install cannot use. */
const unusable = (): BadGatewayError =>
  new BadGatewayError(
    'The license site gave an answer this installation cannot use. Try again in a few minutes.',
    { reasonCode: UNREACHABLE },
  );

const isId = (value: unknown): value is string =>
  typeof value === 'string' && value !== '' && value.length <= MAX_ID_LENGTH;

/** Reads the usage-metrics config: null when absent. A store failure throws, so it never passes for absent. */
export type MetricsConfigReader = () => Promise<unknown>;

/**
 * The usage-metrics config read as the metrics service reads it
 * (`TelemetryService.getConfig`): a value that does not decrypt may predate
 * encryption and is read as it is; text that is not JSON counts as absent,
 * which is when the metrics service writes a fresh config too.
 */
export function metricsConfigReader(
  kv: Pick<KeyValueStoreService, 'get'>,
  encryption: Pick<EncryptionService, 'decrypt'>,
): MetricsConfigReader {
  return async () => {
    const raw = await kv.get<string>(configPaths.metricsCollection);
    if (raw === null || raw === '') return null;
    let text: string;
    try {
      text = encryption.decrypt(raw);
    } catch {
      text = raw;
    }
    try {
      return JSON.parse(text) as unknown;
    } catch {
      return null;
    }
  };
}

/**
 * Changes one stored value only if nobody changed it since it was read,
 * trying again a few times; false when it kept moving.
 */
export type StoreUpdate = (
  key: string,
  change: (current: unknown) => unknown,
) => Promise<boolean>;

/**
 * This install's identifier, kept once made so it never changes: the
 * install's existing one (from usage metrics) if it has one, else a new UUID.
 * A failed read fails the request rather than making an id that would never
 * match the existing one. Kept only if none is stored yet, and read back, so
 * two first calls at the same moment send the same id.
 */
export async function installId(
  store: LicenseStore,
  metricsConfig: MetricsConfigReader,
  update: StoreUpdate,
): Promise<string> {
  const stored = await store.read(INSTALL_ID_KEY);
  if (isId(stored)) return stored;
  const metrics = (await metricsConfig()) as { installId?: unknown } | null;
  const made = isId(metrics?.installId) ? metrics.installId : randomUUID();
  await update(INSTALL_ID_KEY, (current) => (isId(current) ? current : made));
  const kept = await store.read(INSTALL_ID_KEY);
  if (!isId(kept)) {
    throw new BadGatewayError(
      "This installation's ID could not be saved. Try again.",
    );
  }
  return kept;
}

/** When the upgrade grace ends, for a quote's launch offer; left out when none runs. */
async function graceEndsAt(
  store: LicenseStore,
): Promise<{ graceEndsAt?: string }> {
  const now = new Date();
  const endsAt = upgradeGraceEndsAt(await licenseStatus(store, now), now);
  return endsAt === null ? {} : { graceEndsAt: endsAt };
}

/** Parses a request body; the message names the field, never echoes a value. */
function parse<T>(schema: z.ZodType<T>, body: unknown): T {
  const result = schema.safeParse(body ?? {});
  if (!result.success) {
    const issue = result.error.issues[0];
    throw new BadRequestError(
      `Invalid ${issue && issue.path.length > 0 ? issue.path.map(String).join('.') : 'request'}`,
    );
  }
  return result.data;
}

const email = z.string().trim().max(254).check(emailCheck());
const seats = z.number().int().min(1).max(MAX_LICENSE_SEATS);
const opaqueId = z
  .string()
  .min(1)
  .max(MAX_ID_LENGTH)
  .regex(/^[\w.:-]+$/);

const trialStartBody = z.object({ email });
const trialVerifyBody = z.object({
  requestId: opaqueId,
  code: z.string().regex(/^\d{6}$/),
});
const quoteBody = z.object({ seats });
const checkoutBody = z.object({ email, seats });
const claimBody = z.object({ sessionId: opaqueId });
const trialStartAnswer = z.object({
  requestId: opaqueId,
  expiresAt: z.string(),
});
export type TrialStarted = z.infer<typeof trialStartAnswer>;

/** What procurement answers with a key: the key file as JSON text or as the parsed object. */
const keyOf = (answer: unknown): unknown => {
  const key = (answer as { licenseKey?: unknown }).licenseKey;
  if (typeof key !== 'string') return key;
  try {
    return JSON.parse(key) as unknown;
  } catch {
    return key; // the install path refuses it as malformed
  }
};

/** A trial is for an install that never had a key: refused once any key file is stored. */
export async function refuseTrialOnceLicensed(
  store: LicenseStore,
): Promise<void> {
  const files = (await store.read(LICENSE_FILES_KEY)) as {
    licenses?: unknown;
  } | null;
  if (Array.isArray(files?.licenses) && files.licenses.length > 0) {
    throw new ConflictError(
      'This installation already has a license key, so it cannot start a trial.',
      { reasonCode: INSTALL_LICENSED },
    );
  }
}

/** Sends the verification code to the email. Refused once any key was installed here: a trial is for a new install. */
export async function startTrial(
  store: LicenseStore,
  metricsConfig: MetricsConfigReader,
  update: StoreUpdate,
  body: unknown,
): Promise<TrialStarted> {
  const { email: address } = parse(trialStartBody, body);
  await refuseTrialOnceLicensed(store);
  // Checked here: a request id the code form could not send back is no start at all.
  const answer = trialStartAnswer.safeParse(
    await call('trial/start', {
      email: address,
      installUrl: installUrl(),
      installId: await installId(store, metricsConfig, update),
    }),
  );
  if (!answer.success) throw unusable();
  return answer.data;
}

/**
 * Checks the code; the answer's key is for the caller to install, with
 * `refuseTrialOnceLicensed` checked again in the same install step. Refused,
 * before the site is asked, when a key arrived since the code was sent (a
 * purchase or a paste): issued later, the trial would take over from it.
 */
export async function verifyTrial(
  store: LicenseStore,
  body: unknown,
): Promise<unknown> {
  const request = parse(trialVerifyBody, body);
  await refuseTrialOnceLicensed(store);
  return keyOf(await call('trial/verify', request));
}

const cents = z.number().int().min(0);
/** The price as the page shows it; anything else from the site is refused, never rendered. */
const quoteAnswer = z.object({
  seats: z.number().int().min(1),
  chargedSeats: z.number().int().min(1),
  unlimited: z.boolean(),
  listCents: cents,
  discountCents: cents,
  totalCents: cents,
  currency: z.string().regex(/^[A-Za-z]{3}$/),
  launchOffer: z.boolean(),
});
export type Quote = z.infer<typeof quoteAnswer>;

export async function quote(
  store: LicenseStore,
  body: unknown,
): Promise<Quote> {
  const { seats: count } = parse(quoteBody, body);
  const answer = quoteAnswer.safeParse(
    await call('quote', {
      seats: count,
      installUrl: installUrl(),
      ...(await graceEndsAt(store)),
    }),
  );
  if (!answer.success) throw unusable();
  return answer.data;
}

/** Where Stripe Checkout runs; the admin enters a card there, so nowhere else is accepted. */
export const STRIPE_CHECKOUT_HOST = 'checkout.stripe.com';

/** An https address on Stripe Checkout, with no user name or password that could hide another host. */
function isStripeCheckout(value: unknown): value is string {
  if (typeof value !== 'string') return false;
  try {
    const url = new URL(value);
    return (
      url.protocol === 'https:' &&
      url.username === '' &&
      url.password === '' &&
      url.hostname === STRIPE_CHECKOUT_HOST
    );
  } catch {
    return false;
  }
}

/**
 * The checkouts started here and not yet claimed, newest first, so starting
 * another purchase does not lose one already paid.
 * shortcut: only the last MAX_CHECKOUTS are kept; paying an older one leaves its key to the email.
 */
const MAX_CHECKOUTS = 5;
interface StartedCheckout {
  claimToken: string;
  startedAt: string;
}
const checkoutsIn = (stored: unknown): StartedCheckout[] => {
  const kept = stored as { checkouts?: unknown } | null;
  return Array.isArray(kept?.checkouts)
    ? (kept.checkouts as (Partial<StartedCheckout> | null)[]).filter(
        (item): item is StartedCheckout => isId(item?.claimToken),
      )
    : [];
};
const startedCheckouts = async (
  store: LicenseStore,
): Promise<StartedCheckout[]> => checkoutsIn(await store.read(CHECKOUT_KEY));

/** Adds or removes checkouts without losing one stored by a request running at the same moment. */
async function changeCheckouts(
  update: StoreUpdate,
  change: (checkouts: StartedCheckout[]) => StartedCheckout[],
): Promise<void> {
  const changed = await update(CHECKOUT_KEY, (stored) => ({
    checkouts: change(checkoutsIn(stored)),
  }));
  if (!changed) {
    throw new BadGatewayError(
      'Another purchase was being saved at the same moment. Try again.',
    );
  }
}

/** Starts a Stripe checkout; keeps the claim token here and gives the browser only the checkout address. */
export async function startCheckout(
  store: LicenseStore,
  metricsConfig: MetricsConfigReader,
  update: StoreUpdate,
  body: unknown,
): Promise<{ checkoutUrl: string }> {
  const { email: address, seats: count } = parse(checkoutBody, body);
  const url = installUrl();
  const answer = (await call('checkout', {
    email: address,
    seats: count,
    installUrl: url,
    installId: await installId(store, metricsConfig, update),
    returnUrl: `${url}/workspace/license`,
    ...(await graceEndsAt(store)),
  })) as { checkoutUrl?: unknown; claimToken?: unknown };
  const { checkoutUrl, claimToken } = answer;
  // Checked before anything is kept: a refused answer leaves no claim token.
  if (!isStripeCheckout(checkoutUrl) || !isId(claimToken)) throw unusable();
  const startedAt = new Date().toISOString();
  // A retry after a write that committed but reported failure must not add this token twice.
  await changeCheckouts(update, (checkouts) =>
    [
      { claimToken, startedAt },
      ...checkouts.filter((c) => c.claimToken !== claimToken),
    ].slice(0, MAX_CHECKOUTS),
  );
  return { checkoutUrl };
}

export type ClaimAnswer =
  | { status: 'pending' }
  | { status: 'issued'; key: unknown; claimToken: string };

/** Asks for the key of the checkout Stripe returned from; pending until Stripe confirms payment. */
export async function claimCheckout(
  store: LicenseStore,
  body: unknown,
): Promise<ClaimAnswer> {
  const { sessionId } = parse(claimBody, body);
  const started = await startedCheckouts(store);
  if (started.length === 0) {
    throw new NotFoundError(
      'No purchase was started from this installation. If you paid, the key will arrive by email; paste it here.',
      { reasonCode: NO_CHECKOUT },
    );
  }
  // Newest first; the site answers 404 for a token that is not this session's, so the next one is tried.
  let notThisOne: unknown;
  for (const { claimToken } of started) {
    let answer: { status?: unknown };
    try {
      answer = (await call('claim', { sessionId, claimToken })) as {
        status?: unknown;
      };
    } catch (error) {
      if (error instanceof HttpError && error.statusCode === 404) {
        notThisOne = error;
        continue;
      }
      throw error;
    }
    if (answer.status === 'pending') return { status: 'pending' };
    if (answer.status !== 'issued') throw unusable();
    return { status: 'issued', key: keyOf(answer), claimToken };
  }
  throw notThisOne;
}

/** Forgets a checkout once its key is installed, so its token is not kept longer than needed. */
export const forgetCheckout = (
  update: StoreUpdate,
  claimToken: string,
): Promise<void> =>
  changeCheckouts(update, (checkouts) =>
    checkouts.filter((item) => item.claimToken !== claimToken),
  );
