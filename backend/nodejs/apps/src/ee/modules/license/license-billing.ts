// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import axios from 'axios';
import { randomBytes } from 'crypto';
import { z } from 'zod';
import {
  BadGatewayError,
  BadRequestError,
  ConflictError,
  HttpError,
  NotFoundError,
} from '../../../libs/errors/http.errors';
import { emailCheck } from '../../../libs/utils/zod-formats';
import { PUBLIC_URL_ENV } from './license-binding';
import {
  installSigningInput,
  LicenseError,
  verifySignature,
} from './license-codec';
import {
  installedLicenses,
  installId,
  LICENSE_FILES_KEY,
  licenseNow,
  setInstallId,
  type LicenseStore,
} from './license.service';
import { windowStatus } from './license-state';
import {
  INSTALL_ID,
  webOrigin,
  type SignedLicense,
  type VerifiedLicense,
} from './license.types';

/**
 * The billing service's API: registration, emailed codes, checkouts and the
 * subscription. Nothing is sent to it unless an admin starts a trial, a
 * development key or a purchase, apart from the daily refresh of a purchased key.
 */
export const BILLING_URL_ENV = 'PIPESHUB_BILLING_URL';
export const DEFAULT_BILLING_URL = 'https://pay.pipeshub.com';
/** `{ installId, registrationToken }` from registering, kept for good. The token is a credential: never logged or answered. */
export const REGISTRATION_KEY = '/services/licence/registration';
/** `{ emailToken, expiresAt }`: the admin's verified email, for an hour, for a development key or a checkout. */
export const EMAIL_TOKEN_KEY = '/services/licence/emailToken';
/** `{ checkouts: [{ checkoutId, pollToken, startedAt }] }`: purchases started here and not yet paid. */
export const CHECKOUT_KEY = '/services/licence/checkout';

const TIMEOUT_MS = 15_000;

/** Why the call failed, for the page to word: the billing service's codes in lower case, plus these. */
export const UNREACHABLE = 'unreachable';
export const NO_ADDRESS = 'no_address';
export const NO_CHECKOUT = 'no_checkout';
export const INSTALL_LICENSED = 'install_licensed';
export const ALREADY_LICENSED = 'already_licensed';
export const EMAIL_NOT_VERIFIED = 'email_not_verified';
export const SEATS_IN_USE = 'seats_in_use';
export const NO_SUBSCRIPTION = 'no_subscription';
export const SUBSCRIPTION_CANCELLED = 'subscription_cancelled';
export const LICENSE_REVOKED = 'license_revoked';
/** Billing has no subscription for the key: it was signed for an order paid another way. */
const LICENSE_NOT_FOUND = 'license_not_found';
const PAYMENT_FAILED = 'payment_failed';

/** The statuses the billing service refuses with that mean something to the admin; anything else is its failure. */
const PASSED_ON = new Set([400, 402, 404, 409, 410, 422, 429]);
const CODE = /^[A-Z][A-Z0-9_]{1,63}$/;

const billingBase = (): string => {
  const configured = process.env[BILLING_URL_ENV]?.trim() ?? '';
  return (configured === '' ? DEFAULT_BILLING_URL : configured).replace(
    /\/+$/,
    '',
  );
};

const unreachable = (message: string): BadGatewayError =>
  new BadGatewayError(message, { reasonCode: UNREACHABLE });

/** An answer this install cannot use. */
const unusable = (): BadGatewayError =>
  unreachable(
    'The billing service gave an answer this installation cannot use. Try again in a few minutes.',
  );

/** The reason the page words: the code in lower case; a used trial names the limit it hit (`email_used`). */
function reasonOf(code: string, details: unknown): string {
  const limit = (details as { limit?: unknown } | null)?.limit;
  if (
    code === 'TRIAL_USED' &&
    typeof limit === 'string' &&
    /^[a-z]{1,20}$/.test(limit)
  ) {
    return `${limit}_used`;
  }
  return code.toLowerCase();
}

/**
 * Calls the billing service; a refusal keeps its code (as `reasonCode`) and plain-language message.
 * Through the default axios instance, so each call writes its `upstream.call.end`; it never resends a POST.
 */
async function call(
  method: 'GET' | 'POST',
  path: string,
  options: { body?: unknown; bearer?: string } = {},
): Promise<Record<string, unknown>> {
  let status: number;
  let answer: unknown;
  try {
    const reply = await axios.request<unknown>({
      method,
      url: `${billingBase()}${path}`,
      data: options.body,
      headers:
        options.bearer !== undefined
          ? { authorization: `Bearer ${options.bearer}` }
          : {},
      signal: AbortSignal.timeout(TIMEOUT_MS),
      // A redirect is answered as its 3xx, which is not passed on: never followed.
      maxRedirects: 0,
      validateStatus: () => true,
    });
    status = reply.status;
    answer = reply.data ?? null;
  } catch {
    throw unreachable(
      'The billing service could not be reached from this server. Get a key from PipesHub instead and paste it here.',
    );
  }
  if (status === 204) return {};
  if (status >= 200 && status < 300) {
    if (answer !== null && typeof answer === 'object')
      return answer as Record<string, unknown>;
    throw unusable();
  }
  const { code, message, details } =
    (
      answer as {
        error?: { code?: unknown; message?: unknown; details?: unknown };
      } | null
    )?.error ?? {};
  const reason =
    typeof code === 'string' && CODE.test(code)
      ? reasonOf(code, details)
      : undefined;
  const text =
    typeof message === 'string' && message !== ''
      ? message.slice(0, 500)
      : 'The billing service refused the request.';
  // Never a 401 to the page, which would take it for its own sign-in ending: an email to verify again is a 400.
  if (status === 401 && reason === EMAIL_NOT_VERIFIED)
    throw new BadRequestError(text, { reasonCode: reason });
  if (!PASSED_ON.has(status)) {
    throw unreachable(
      'The billing service could not complete the request. Try again in a few minutes.',
    );
  }
  const paymentUrl = (details as { paymentUrl?: unknown } | null | undefined)
    ?.paymentUrl;
  throw new HttpError(
    'BILLING_REFUSED',
    text,
    status,
    reason !== undefined
      ? {
          reasonCode: reason,
          // Stripe's page is always https, also where the billing service itself is not.
          ...(isSafeLink(paymentUrl) && paymentUrl.startsWith('https:')
            ? { paymentUrl }
            : {}),
        }
      : undefined,
  );
}

/** Whether an error is the billing service's refusal with this reason. */
export const refusedWith = (error: unknown, reason: string): boolean =>
  error instanceof HttpError && error.metadata?.reasonCode === reason;

/** The address users open: Stripe returns there, and the billing service shows it to sales. */
function installUrl(): string {
  const origin = webOrigin(process.env[PUBLIC_URL_ENV]);
  if (origin === null) {
    throw new BadRequestError(
      'Set FRONTEND_PUBLIC_URL to the web address your users open, then restart, before buying.',
      { reasonCode: NO_ADDRESS },
    );
  }
  return origin;
}

/** Where Stripe and the billing portal send the admin back: the licence page. */
const licencePage = (): string => `${installUrl()}/workspace/license`;

/**
 * Changes one stored value only if nobody changed it since it was read,
 * trying again a few times; false when it kept moving.
 */
export type StoreUpdate = (
  key: string,
  change: (current: unknown) => unknown,
) => Promise<boolean>;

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
/** What the billing service sells self-serve; larger orders go through sales. */
export const MAX_SELF_SERVE_SEATS = 1000;
const seats = z.number().int().min(1).max(MAX_SELF_SERVE_SEATS);
const orgName = z.string().trim().min(1).max(200).optional();
const opaqueId = z
  .string()
  .min(1)
  .max(255)
  .regex(/^[\w.:-]+$/);
const code = z.string().regex(/^\d{6}$/);
const CHECKOUT_ID = /^chk_[A-Za-z0-9_-]{8,64}$/;
const checkoutId = z.string().regex(CHECKOUT_ID);
const POLL_TOKEN = /^[A-Za-z0-9_-]{20,128}$/;
const codeAnswer = z.object({ requestId: opaqueId, code });

const codeStarted = z.object({ requestId: opaqueId, expiresAt: z.string() });
export type CodeStarted = z.infer<typeof codeStarted>;
/** Checked here: a request id the code form could not send back is no start at all. */
const startedOrUnusable = (answer: unknown): CodeStarted => {
  const parsed = codeStarted.safeParse(answer);
  if (!parsed.success) throw unusable();
  return parsed.data;
};

// Registration

const registration = z.object({
  installId: z.string().regex(INSTALL_ID),
  registrationToken: z.string().min(1).max(4096),
});
type Registration = z.infer<typeof registration>;
const registrationIn = (stored: unknown): Registration | null => {
  const parsed = registration.safeParse(stored);
  return parsed.success ? parsed.data : null;
};

/**
 * Registers with the billing service. The answer must be signed, by a key this
 * build trusts, over the challenge made here: a stand-in for the billing
 * service can then not give this install an ID another install already has,
 * which would run one purchased key on both. Checked once, as it arrives:
 * whoever can edit the store could copy a signed answer with its challenge too.
 */
async function register(): Promise<Registration> {
  const challenge = randomBytes(32).toString('base64url');
  const answer = await call('POST', '/v1/installs/register', {
    body: { challenge },
  });
  const made = registrationIn(answer);
  if (!made || typeof answer.signature !== 'string') throw unusable();
  const checked = verifySignature(
    installSigningInput(made.installId, challenge),
    answer.signature,
  );
  if (checked === 'NO_TRUSTED_KEY') throw new LicenseError(checked);
  if (checked !== 'ok') throw unusable();
  return made;
}

/**
 * This install's registration token, registering with the billing service on
 * first use. Kept only if none is stored yet, and read back, so two first
 * calls at the same moment use one install ID. The install ID is stored with
 * `setInstallId`, which binds every key the billing service issues to it.
 */
export async function registrationToken(
  store: LicenseStore,
  update: StoreUpdate,
): Promise<string> {
  let kept = registrationIn(await store.read(REGISTRATION_KEY));
  if (!kept) {
    const made = await register();
    await update(
      REGISTRATION_KEY,
      (current) => registrationIn(current) ?? made,
    );
    kept = registrationIn(await store.read(REGISTRATION_KEY));
    if (!kept) {
      throw new BadGatewayError(
        "This installation's registration could not be saved. Try again.",
      );
    }
  }
  if ((await installId(store)) !== kept.installId)
    await setInstallId(store, kept.installId);
  return kept.registrationToken;
}

// The email check, for a development key or a purchase

/** Emails the admin a 6-digit code; `verifyEmail` trades it for an email token kept here. */
export async function startEmailCheck(
  store: LicenseStore,
  update: StoreUpdate,
  body: unknown,
): Promise<CodeStarted> {
  const { email: address } = parse(z.object({ email }), body);
  return startedOrUnusable(
    await call('POST', '/v1/installs/email/start', {
      body: {
        registrationToken: await registrationToken(store, update),
        email: address,
      },
    }),
  );
}

const emailVerified = z.object({
  emailToken: z.string().min(1).max(4096),
  expiresAt: z.string().refine((value) => !Number.isNaN(Date.parse(value))),
});

/** Checks the code; the email token stays here, and the page learns only until when the check holds. */
export async function verifyEmail(
  store: LicenseStore,
  body: unknown,
): Promise<{ verified: true; expiresAt: string }> {
  const request = parse(codeAnswer, body);
  const answer = emailVerified.safeParse(
    await call('POST', '/v1/installs/email/verify', { body: request }),
  );
  if (!answer.success) throw unusable();
  await store.write(EMAIL_TOKEN_KEY, answer.data);
  return { verified: true, expiresAt: answer.data.expiresAt };
}

/** The email token from the last check, while it holds; otherwise the admin verifies again. */
async function emailToken(store: LicenseStore, now: Date): Promise<string> {
  const stored = emailVerified.safeParse(await store.read(EMAIL_TOKEN_KEY));
  if (stored.success && Date.parse(stored.data.expiresAt) > now.getTime())
    return stored.data.emailToken;
  throw new BadRequestError(
    'Verify your email first. The check lasts an hour.',
    { reasonCode: EMAIL_NOT_VERIFIED },
  );
}

/** The key file in an answer, for the caller to check and install; the install path refuses anything else. */
const keyIn = (answer: Record<string, unknown>): unknown => answer.license;

// Trial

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

/** Emails a trial code. Refused once any key was installed here: a trial is for a new install. */
export async function startTrial(
  store: LicenseStore,
  update: StoreUpdate,
  body: unknown,
): Promise<CodeStarted> {
  const request = parse(z.object({ email, orgName }), body);
  await refuseTrialOnceLicensed(store);
  return startedOrUnusable(
    await call('POST', '/v1/installs/trial/start', {
      body: {
        registrationToken: await registrationToken(store, update),
        ...request,
      },
    }),
  );
}

/**
 * Checks the code; the answer's key is for the caller to install, with
 * `refuseTrialOnceLicensed` checked again in the same install step. Refused,
 * before the billing service is asked, when a key arrived since the code was sent.
 */
export async function verifyTrial(
  store: LicenseStore,
  body: unknown,
): Promise<unknown> {
  const request = parse(codeAnswer, body);
  await refuseTrialOnceLicensed(store);
  return keyIn(
    await call('POST', '/v1/installs/trial/verify', { body: request }),
  );
}

// Development key

/** The one-time development key for the verified email: six months, never renewed. */
export async function developmentKey(
  store: LicenseStore,
  update: StoreUpdate,
  body: unknown,
  now: Date = new Date(),
): Promise<unknown> {
  const request = parse(z.object({ orgName }), body);
  return keyIn(
    await call('POST', '/v1/installs/development', {
      body: {
        registrationToken: await registrationToken(store, update),
        emailToken: await emailToken(store, now),
        ...request,
      },
    }),
  );
}

// Checkout

/**
 * The checkouts started here and not yet paid, newest first, so starting
 * another purchase does not lose one already paid.
 * shortcut: only the last MAX_CHECKOUTS are kept; paying an older one leaves its key to the email.
 */
const MAX_CHECKOUTS = 5;
interface StartedCheckout {
  checkoutId: string;
  pollToken: string;
  startedAt: string;
}
const checkoutsIn = (stored: unknown): StartedCheckout[] => {
  const kept = stored as { checkouts?: unknown } | null;
  return Array.isArray(kept?.checkouts)
    ? (kept.checkouts as (Partial<StartedCheckout> | null)[]).filter(
        (item): item is StartedCheckout =>
          typeof item?.checkoutId === 'string' &&
          CHECKOUT_ID.test(item.checkoutId) &&
          typeof item.pollToken === 'string' &&
          POLL_TOKEN.test(item.pollToken),
      )
    : [];
};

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

/**
 * Where the browser may be sent: over https, or on the configured billing
 * service's own origin (its development pages), with no user name or password.
 */
function isSafeLink(value: unknown): value is string {
  if (typeof value !== 'string') return false;
  try {
    const url = new URL(value);
    return (
      (url.protocol === 'https:' ||
        url.origin === new URL(billingBase()).origin) &&
      url.username === '' &&
      url.password === ''
    );
  } catch {
    return false;
  }
}

/** The billing service's redirect for this checkout, on its own origin, which hops to Stripe: the browser goes nowhere else. */
const isCheckoutRedirect = (value: unknown, id: string): value is string =>
  isSafeLink(value) &&
  new URL(value).origin === new URL(billingBase()).origin &&
  new URL(value).pathname === `/v1/checkouts/${id}/redirect`;

/** Refuses a seat count below the people already holding a seat. */
async function refuseBelowPeople(
  count: number,
  peopleHoldingSeats: () => Promise<number>,
): Promise<void> {
  const used = await peopleHoldingSeats();
  if (count >= used) return;
  throw new BadRequestError(
    `${String(used)} people already hold a seat. Choose at least ${String(used)}, or remove people first.`,
    { reasonCode: SEATS_IN_USE },
  );
}

/** Whether no subscription can renew the key: cancelled, revoked, or never one. A late payment can still renew any other. */
async function subscriptionEnded(
  store: LicenseStore,
  now: Date,
): Promise<boolean> {
  try {
    return (await fetchSubscription(store, now))?.view.status === 'canceled';
  } catch (error) {
    if (
      refusedWith(error, LICENSE_REVOKED) ||
      refusedWith(error, LICENSE_NOT_FOUND)
    )
      return true;
    throw error;
  }
}

/**
 * Starts a purchase for the verified email; refused below the people already here, and while a subscription's key runs or,
 * in that key's grace, could still be renewed, so nobody pays for two subscriptions (the page hides buying the same
 * way). Keeps the poll token here and gives the browser only the redirect.
 */
export async function startCheckout(
  store: LicenseStore,
  update: StoreUpdate,
  body: unknown,
  peopleHoldingSeats: () => Promise<number>,
  now: Date = new Date(),
): Promise<{ url: string; launchOffer: boolean }> {
  const request = parse(
    z.object({
      plan: z.enum(['business_monthly', 'business_annual']),
      seats,
      orgName,
    }),
    body,
  );
  // The bought key's own window: a key issued for an address can run beside it and says nothing about the subscription.
  // One dated ahead counts too: billing never issues that, so this server's clock is behind and the subscription is paid.
  const held = await subscriptionLicense(store, now);
  const window =
    held &&
    windowStatus(held.endDate, held.graceEndsAt, await licenseNow(store, now));
  if (
    window !== null &&
    window !== 'expired' &&
    (window !== 'grace' || !(await subscriptionEnded(store, now)))
  )
    throw new ConflictError(
      'This installation already has a subscription. Change or settle it on the License page instead.',
      { reasonCode: ALREADY_LICENSED },
    );
  await refuseBelowPeople(request.seats, peopleHoldingSeats);
  const answer = await call('POST', '/v1/checkouts', {
    body: {
      registrationToken: await registrationToken(store, update),
      emailToken: await emailToken(store, now),
      publicUrl: installUrl(),
      returnUrl: licencePage(),
      ...request,
    },
  });
  const { checkoutId: id, pollToken, url, launchOffer } = answer;
  // Checked before anything is kept: a refused answer leaves no poll token.
  if (
    typeof id !== 'string' ||
    !CHECKOUT_ID.test(id) ||
    typeof pollToken !== 'string' ||
    !POLL_TOKEN.test(pollToken) ||
    !isCheckoutRedirect(url, id)
  ) {
    throw unusable();
  }
  // A retry after a write that committed but reported failure must not add this checkout twice.
  await changeCheckouts(update, (checkouts) =>
    [
      { checkoutId: id, pollToken, startedAt: now.toISOString() },
      ...checkouts.filter((c) => c.checkoutId !== id),
    ].slice(0, MAX_CHECKOUTS),
  );
  return { url, launchOffer: launchOffer === true };
}

/** A checkout started here, or a 404 that says none was. */
async function startedCheckout(
  store: LicenseStore,
  body: unknown,
): Promise<StartedCheckout> {
  const { checkoutId: id } = parse(z.object({ checkoutId }), body);
  const started = checkoutsIn(await store.read(CHECKOUT_KEY)).find(
    (item) => item.checkoutId === id,
  );
  if (!started) {
    throw new NotFoundError(
      'This purchase was not started from this installation. If you paid, the key will arrive by email; paste it here.',
      { reasonCode: NO_CHECKOUT },
    );
  }
  return started;
}

const CHECKOUT_STATUSES = [
  'open',
  'processing',
  'paid',
  'expired',
  'failed',
  'refunded',
] as const;
export type CheckoutStatus = (typeof CHECKOUT_STATUSES)[number];
export type CheckoutAnswer =
  | { status: Exclude<CheckoutStatus, 'paid'>; emailedTo: string | null }
  | {
      status: 'paid';
      emailedTo: string | null;
      key: unknown;
      checkoutId: string;
    };

/** A checkout's status and, once paid, its key for the caller to install. Payment is proven here, never by the return URL. */
export async function pollCheckout(
  store: LicenseStore,
  body: unknown,
): Promise<CheckoutAnswer> {
  const started = await startedCheckout(store, body);
  const answer = await call('GET', `/v1/checkouts/${started.checkoutId}`, {
    bearer: started.pollToken,
  });
  const status = CHECKOUT_STATUSES.find((value) => value === answer.status);
  if (status === undefined) throw unusable();
  const emailedTo =
    typeof answer.emailedTo === 'string'
      ? answer.emailedTo.slice(0, 254)
      : null;
  if (status !== 'paid') return { status, emailedTo };
  // Paid, then revoked by a lost dispute: no key, so the same as refunded for this page.
  return answer.license !== null && answer.license !== undefined
    ? { status, emailedTo, key: answer.license, checkoutId: started.checkoutId }
    : { status: 'refunded', emailedTo };
}

/** Tells the billing service the admin came back without paying. */
export async function reportReturned(
  store: LicenseStore,
  body: unknown,
): Promise<Record<string, never>> {
  const started = await startedCheckout(store, body);
  await call('POST', `/v1/checkouts/${started.checkoutId}/events`, {
    bearer: started.pollToken,
    body: { type: 'returned' },
  });
  return {};
}

/** Forgets a checkout once its key is installed, so its poll token is not kept longer than needed. */
export const forgetCheckout = (
  update: StoreUpdate,
  id: string,
): Promise<void> =>
  changeCheckouts(update, (checkouts) =>
    checkouts.filter((item) => item.checkoutId !== id),
  );

// The subscription

/** The key as the subscription calls take it: base64url of the key file's JSON. */
const bearerOf = (file: SignedLicense): string =>
  Buffer.from(JSON.stringify(file), 'utf8').toString('base64url');

/**
 * The purchased key the subscription calls are made with: the newest issued
 * of the billing service's `pro` keys installed here, ended ones included,
 * since a lapsed install still reads its status and opens the portal with one.
 */
async function subscriptionLicense(
  store: LicenseStore,
  clock: Date,
): Promise<VerifiedLicense | null> {
  const purchased = (await installedLicenses(store, clock)).filter(
    (license) =>
      license.payload.type === 'pro' && license.payload.installId !== undefined,
  );
  purchased.sort((a, b) => b.issuedAt.getTime() - a.issuedAt.getTime());
  return purchased[0] ?? null;
}

/** `subscriptionLicense`, as its key file. */
export const subscriptionKey = async (
  store: LicenseStore,
  clock: Date = new Date(),
): Promise<SignedLicense | null> =>
  (await subscriptionLicense(store, clock))?.file ?? null;

const subscriptionAnswer = z.object({
  status: z.string().max(64),
  plan: z.string().max(64),
  seats: z.number().int(),
  currentPeriodEnd: z.string().nullable(),
  cancelAtPeriodEnd: z.boolean(),
  /** The lower count that starts at the next renewal; null while no decrease waits. */
  renewalSeats: z.number().int().nullable().default(null),
  /** More seats whose charge is not paid, with Stripe's page for it; null when none waits, left out when billing does not say. */
  unpaidSeats: z
    .object({
      seats: z.number().int(),
      paymentUrl: z
        .string()
        .refine((url) => isSafeLink(url) && url.startsWith('https:')),
    })
    .nullable()
    .optional()
    .catch(undefined),
  licenseExpiresAt: z.string(),
  license: z.unknown(),
});
/** What the page is shown: everything but the key, which stays here. */
export type SubscriptionView = Omit<
  z.infer<typeof subscriptionAnswer>,
  'license'
>;
export interface SubscriptionAnswer {
  view: SubscriptionView;
  key: unknown;
}

const subscriptionOf = (answer: unknown): SubscriptionAnswer => {
  const parsed = subscriptionAnswer.safeParse(answer);
  if (!parsed.success) throw unusable();
  const { license, ...view } = parsed.data;
  return { view, key: license };
};

const newestKeyIdOf = (key: unknown): unknown =>
  (key as { license?: { licenseId?: unknown } } | null)?.license?.licenseId;

async function requireSubscriptionKey(
  store: LicenseStore,
): Promise<SignedLicense> {
  const key = await subscriptionKey(store);
  if (!key) {
    throw new NotFoundError('No purchased license key is installed here.', {
      reasonCode: NO_SUBSCRIPTION,
    });
  }
  return key;
}

/**
 * The subscription as the billing service has it now, with its newest key and
 * whether that differs from the one held; null with no purchased key here.
 */
export async function fetchSubscription(
  store: LicenseStore,
  clock: Date = new Date(),
): Promise<(SubscriptionAnswer & { newer: boolean }) | null> {
  const current = await subscriptionKey(store, clock);
  if (!current) return null;
  const answer = subscriptionOf(
    await call('GET', '/v1/subscription', { bearer: bearerOf(current) }),
  );
  return {
    ...answer,
    newer: newestKeyIdOf(answer.key) !== current.license.licenseId,
  };
}

const plansAnswer = z.object({
  plans: z.array(
    z.object({
      id: z.enum(['business_monthly', 'business_annual']),
      unitAmount: z.number().int().nonnegative(),
      currency: z.string().regex(/^[a-z]{3}$/),
    }),
  ),
  launchOffer: z
    .object({
      percentOff: z.number().positive().max(100),
      // A real calendar date with a timezone, so every browser hides the offer at the same instant.
      endsAt: z.iso.datetime({ offset: true }),
    })
    .nullable(),
});
export type PlansAnswer = z.infer<typeof plansAnswer>;

/** The plans' prices per seat and the launch offer while it runs, shown on the buy form. Display only: Stripe charges. */
export async function plans(): Promise<PlansAnswer> {
  // A purchase needs it, so the buy form says so when it opens, not after the emailed code.
  installUrl();
  const answer = plansAnswer.safeParse(await call('GET', '/v1/plans'));
  if (!answer.success) throw unusable();
  return answer.data;
}

/**
 * The token kept from registering, which spending on the subscription needs as well as the key. Never registers
 * here: a new install ID would stop every key bound to the old one.
 */
async function heldToken(store: LicenseStore): Promise<string> {
  const kept = registrationIn(await store.read(REGISTRATION_KEY));
  if (kept) return kept.registrationToken;
  throw new ConflictError(
    "This installation's registration with the billing service is missing. Contact PipesHub to change this subscription.",
  );
}

/**
 * Changes the seats; a lower count is refused below the people already holding one. More seats are charged now; fewer
 * start at the next renewal (`renewalSeats`), so a cancelled subscription, which has none, refuses them. More seats
 * need `paidSeats`, the count the admin was shown, which the billing service checks as it charges: once a waiting decrease
 * has started, what looked like fewer seats is more. Answers with the newest key to install, or, when the charge is
 * not finished (the bank asks for a confirmation, or the card was declined), with Stripe's page to finish it on. That
 * is an answer and not an error, so the link is never logged with one.
 */
export async function changeSeats(
  store: LicenseStore,
  body: unknown,
  peopleHoldingSeats: () => Promise<number>,
): Promise<SubscriptionAnswer | { paymentUrl: string }> {
  const { seats: count, paidSeats } = parse(
    z.object({ seats, paidSeats: z.number().int().optional() }),
    body,
  );
  const key = await requireSubscriptionKey(store);
  const registration = await heldToken(store);
  // The subscription's own seats: the key held can be from before a change that has since started.
  const { view } = subscriptionOf(
    await call('GET', '/v1/subscription', { bearer: bearerOf(key) }),
  );
  // Keeping or adding seats is never checked against the people here: over their seats, that is how an admin takes a decrease back.
  if (count < view.seats) {
    await refuseBelowPeople(count, peopleHoldingSeats);
    if (view.cancelAtPeriodEnd)
      throw new ConflictError(
        'This subscription is cancelled, so there is no renewal for a lower number to start at.',
        { reasonCode: SUBSCRIPTION_CANCELLED },
      );
  }
  try {
    return subscriptionOf(
      await call('POST', '/v1/subscription/seats', {
        bearer: bearerOf(key),
        body: { registrationToken: registration, seats: count, paidSeats },
      }),
    );
  } catch (error) {
    const paymentUrl: unknown =
      error instanceof HttpError && refusedWith(error, PAYMENT_FAILED)
        ? error.metadata?.paymentUrl
        : undefined;
    if (typeof paymentUrl === 'string') return { paymentUrl };
    throw error;
  }
}

/** A link to Stripe's billing portal (card, invoices, cancelling), made on click since it is short-lived. */
export async function billingPortal(
  store: LicenseStore,
): Promise<{ url: string }> {
  const key = await requireSubscriptionKey(store);
  const { url } = await call('POST', '/v1/subscription/portal', {
    bearer: bearerOf(key),
    body: {
      registrationToken: await heldToken(store),
      returnUrl: licencePage(),
    },
  });
  if (!isSafeLink(url)) throw unusable();
  return { url };
}

/** Best effort: tells the billing service which install uses a purchased key. A failure changes nothing here. */
export async function checkIn(
  store: LicenseStore,
  key: unknown,
): Promise<void> {
  try {
    const kept = registrationIn(await store.read(REGISTRATION_KEY));
    if (!kept) return;
    await call('POST', '/v1/licenses/activate', {
      body: { license: key, registrationToken: kept.registrationToken },
    });
  } catch {
    // Informational only: the key in hand decides, never this call.
  }
}

// The daily refresh

const DAY_MS = 24 * 60 * 60 * 1000;
/** How often a purchased key is refreshed; in its last week, and through its grace, more often. */
export const REFRESH_INTERVAL_MS = DAY_MS;
export const LAST_WEEK_REFRESH_INTERVAL_MS = 4 * 60 * 60 * 1000;
/** After a failed refresh, the next try waits this long. */
export const REFRESH_RETRY_MS = 60 * 60 * 1000;

/** Keys the billing service said are revoked: not asked about again by this process; they lapse on their own. */
const revoked = new Set<string>();
let nextRefresh = 0;

/** How long a purchase started here is asked about: a card is charged at once, a bank debit can take days. */
export const COLLECT_FOR_MS = 14 * DAY_MS;
/** While its payment page can be open, a purchase is asked about at every check; after that, once an hour. */
const PAYMENT_PAGE_MS = 2 * 60 * 60 * 1000;
/** When each started checkout is asked about next, by this process. */
const nextCollect = new Map<string, number>();

/** Test seam: forget the refresh schedule, the revoked keys and the purchases asked about. */
export function resetRefreshForTesting(): void {
  revoked.clear();
  nextRefresh = 0;
  nextCollect.clear();
}

/**
 * Installs the key of each purchase started here and since paid, for a buyer who never came back from the payment
 * page. Returns what failed; that is tried again an hour later and never stops the others. A collected purchase is
 * kept, no longer asked about: the buyer may yet come back, days later for a bank debit, and the return page asks for it.
 */
export async function collectPaidCheckouts(
  store: LicenseStore,
  install: (key: unknown) => Promise<void>,
  now: Date = new Date(),
): Promise<string[]> {
  const errors: string[] = [];
  const at = now.getTime();
  // Oldest first, so the newest key is installed last, as when each was collected on return.
  for (const { checkoutId: id, startedAt } of checkoutsIn(
    await store.read(CHECKOUT_KEY),
  ).reverse()) {
    const age = at - Date.parse(startedAt);
    if (!(age < COLLECT_FOR_MS) || at < (nextCollect.get(id) ?? 0)) continue;
    nextCollect.set(id, at + (age < PAYMENT_PAGE_MS ? 0 : REFRESH_RETRY_MS));
    try {
      const answer = await pollCheckout(store, { checkoutId: id });
      if (answer.status === 'paid') await install(answer.key);
      // Collected, or closed for good as far as this page goes: a key paid through a sales link comes by email.
      if (answer.status !== 'open' && answer.status !== 'processing')
        nextCollect.set(id, Infinity);
    } catch (error) {
      nextCollect.set(id, at + REFRESH_RETRY_MS);
      errors.push(error instanceof Error ? error.message : String(error));
    }
  }
  return errors;
}

export type RefreshOutcome =
  | {
      outcome:
        | 'none'
        | 'notDue'
        | 'unchanged'
        | 'installed'
        | 'revoked'
        | 'revokedEarlier';
    }
  | { outcome: 'failed'; error: string };

/**
 * The daily refresh: asks the billing service for the subscription's newest
 * key and installs it when it differs from the one held. `install` is the
 * product's own offline check and store. Never throws.
 */
export async function refreshSubscriptionIfDue(
  store: LicenseStore,
  install: (key: unknown) => Promise<void>,
  now: Date = new Date(),
): Promise<RefreshOutcome> {
  if (now.getTime() < nextRefresh) return { outcome: 'notDue' };
  try {
    const current = await subscriptionKey(store, now);
    if (!current) return { outcome: 'none' };
    if (revoked.has(current.license.licenseId))
      return { outcome: 'revokedEarlier' };
    const lastWeek =
      Date.parse(current.license.endDate) - now.getTime() < 7 * DAY_MS;
    nextRefresh =
      now.getTime() +
      (lastWeek ? LAST_WEEK_REFRESH_INTERVAL_MS : REFRESH_INTERVAL_MS);
    let fetched;
    try {
      fetched = await fetchSubscription(store, now);
    } catch (error) {
      if (refusedWith(error, LICENSE_NOT_FOUND)) return { outcome: 'none' };
      if (!refusedWith(error, LICENSE_REVOKED)) throw error;
      revoked.add(current.license.licenseId);
      return { outcome: 'revoked' };
    }
    if (!fetched?.newer) return { outcome: fetched ? 'unchanged' : 'none' };
    await install(fetched.key);
    return { outcome: 'installed' };
  } catch (error) {
    nextRefresh = now.getTime() + REFRESH_RETRY_MS;
    return {
      outcome: 'failed',
      error: error instanceof Error ? error.message : String(error),
    };
  }
}
