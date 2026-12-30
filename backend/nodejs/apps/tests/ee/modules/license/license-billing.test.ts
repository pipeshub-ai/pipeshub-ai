// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import 'reflect-metadata';
import { expect } from 'chai';
import { generateKeyPairSync, randomUUID, sign, type KeyObject } from 'crypto';
import express from 'express';
import { Container } from 'inversify';
import type { Server } from 'http';
import type { AddressInfo } from 'net';
import sinon from 'sinon';
import { PUBLIC_URL_ENV } from '../../../../src/ee/modules/license/license-binding';
import {
  collectPurchases,
  createLicenseRouter,
  encryptedLicenseStore,
  encryptedUpdate,
  FIRST_REPORT_RECHECK_MS,
  startLicenseCheck,
  stopLicenseCheck,
} from '../../../../src/ee/modules/license/license-boot';
import {
  BILLING_URL_ENV,
  changeSeats,
  CHECKOUT_KEY,
  COLLECT_FOR_MS,
  EMAIL_TOKEN_KEY,
  REFRESH_RETRY_MS,
  REGISTRATION_KEY,
  refreshSubscriptionIfDue,
  resetRefreshForTesting,
  startCheckout,
} from '../../../../src/ee/modules/license/license-billing';
import {
  installSigningInput,
  licenseSigningInput,
} from '../../../../src/ee/modules/license/license-codec';
import { useLicenseKeysForTesting } from '../../../../src/ee/modules/license/license-keys';
import {
  CLOCK_KEY,
  INSTALL_AFFECTED_KEY,
  installedLicenses,
  installId,
  LICENSE_FILES_KEY,
  licenseNow,
  licenseStatus,
  setInstallId,
  type LicenseStore,
} from '../../../../src/ee/modules/license/license.service';
import {
  LICENSE_FORMAT,
  type LicensePayload,
  type SignedLicense,
} from '../../../../src/ee/modules/license/license.types';
import { BaseError } from '../../../../src/libs/errors/base.error';
import { setIdentityPort } from '../../../../src/libs/repositories/identity';
import { setUserRepository } from '../../../../src/libs/repositories/user';
import * as userAdminService from '../../../../src/modules/user_management/services/user-admin.service';

const DAY_MS = 24 * 60 * 60 * 1000;
const ADDRESS = 'https://search.billing.test';
const INSTALL = '2e4af1ad-5bb0-4ef8-8104-ebeb2da2721f';
const OTHER_INSTALL = '393a38d1-50ba-49d4-9a59-fd5b41af62a6';
const REGISTRATION_TOKEN = 'registration.token.never.leaves.the.server';
const EMAIL_TOKEN = 'email.token.never.leaves.the.server';
const POLL_TOKEN = 'YExTP1XWw01gQTRmxQjUOn8v_BZkoR_NiozHWg2OmSQ';
const CHECKOUT = 'chk_bvQ7o1N29dEueYVkT1H45w';

/** Encryption with a fresh IV each time, like the real one: the same JSON never encrypts to the same text twice. */
const ivEncryption = {
  encrypt: (text: string): string => `iv:${randomUUID()}:${text}`,
  decrypt: (text: string): string => {
    if (!text.startsWith('iv:')) throw new Error('not encrypted');
    return text.slice(3 + 36 + 1);
  },
};

/** The configuration store in memory, as the routes use it: encrypted values, and compare-and-set on the stored text. */
class MemoryStore implements LicenseStore {
  data = new Map<string, string>();
  private readonly kv = {
    get: async <T>(key: string): Promise<T | null> =>
      (this.data.get(key) ?? null) as T | null,
    set: async (key: string, value: unknown): Promise<void> => {
      this.data.set(key, value as string);
    },
    compareAndSet: async <T>(
      key: string,
      expected: T | null,
      next: T,
    ): Promise<boolean> => {
      if ((this.data.get(key) ?? null) !== expected) return false;
      this.data.set(key, next as string);
      return true;
    },
  };
  private readonly inner = encryptedLicenseStore(this.kv, ivEncryption);
  /** The routes' compare-and-set update; not named `update`, which the licence store contract reads differently. */
  readonly updateStored = encryptedUpdate(this.kv, ivEncryption);
  read(key: string): Promise<unknown> {
    return this.inner.read(key);
  }
  write(key: string, value: unknown): Promise<void> {
    return this.inner.write(key, value);
  }
  /** Every stored value, decrypted, as one text: what must never hold a credential is checked against it. */
  text(): string {
    return [...this.data.values()].join('\n');
  }
}

/** What the fake billing service answers next, per `METHOD path`; the default is a 500. */
type Answer = { status: number; body?: unknown };
type Reply = Answer | ((request: Seen) => Answer);
interface Seen {
  method: string;
  path: string;
  body: Record<string, unknown>;
  authorization: string | undefined;
}

// Four parameters, or Express does not treat it as the error handler.
// eslint-disable-next-line @typescript-eslint/no-unused-vars
const sendError: express.ErrorRequestHandler = (err, _req, res, _next) => {
  const error = err as BaseError;
  res.status(err instanceof BaseError ? error.statusCode : 500).json({
    code: error.code,
    message: error.message,
    reasonCode: error.metadata?.reasonCode,
  });
};

const refusal = (status: number, code: string, details?: unknown): Answer => ({
  status,
  body: {
    error: { code, message: `refused: ${code}`, requestId: 'r', details },
  },
});

describe('licence: trial, development key, purchase and renewal through the billing service', () => {
  let privateKey: KeyObject;
  let restoreKeys: () => void;
  let previous: Record<string, string | undefined>;
  let store: MemoryStore;
  let caller: Record<string, unknown>;
  let replies: Record<string, Reply>;
  let calls: Seen[];
  let billing: Server;
  let billingUrl: string;

  const signed = (
    overrides: Partial<LicensePayload> = {},
    key: KeyObject = privateKey,
  ): SignedLicense => {
    const now = Date.now();
    const license: LicensePayload = {
      version: 1,
      licenseId: `lic_${randomUUID().replace(/-/g, '').slice(0, 22)}`,
      licensee: 'Acme Corp',
      type: 'pro',
      seats: 25,
      startDate: new Date(now - 1000).toISOString().replace(/\.\d+Z$/, 'Z'),
      endDate: new Date(now + 30 * DAY_MS)
        .toISOString()
        .replace(/\.\d+Z$/, 'Z'),
      issuedAt: new Date(now - 1000).toISOString().replace(/\.\d+Z$/, 'Z'),
      installId: INSTALL,
      ...overrides,
    };
    if (license.installId === undefined) delete license.installId;
    return {
      format: LICENSE_FORMAT,
      keyId: 'billing-test',
      license,
      signature: sign(null, licenseSigningInput(license), key).toString(
        'base64url',
      ),
    };
  };
  /** The key a bearer header carries: base64url of the key file's JSON (canonical, as the install stores it). */
  const keyIn = (authorization: string | undefined): unknown =>
    JSON.parse(
      Buffer.from(
        (authorization ?? '').replace(/^Bearer /, ''),
        'base64url',
      ).toString('utf8'),
    );

  const serve = async <T>(fn: (url: string) => Promise<T>): Promise<T> => {
    const app = express();
    app.use(express.json());
    const container = new Container();
    container.bind('AuthMiddleware').toConstantValue({
      authenticate(req: any, _res: unknown, next: () => void) {
        req.user = caller;
        next();
      },
    } as never);
    app.use(
      '/api/v1/license',
      createLicenseRouter(container, store, store.updateStored),
    );
    app.use(sendError);
    const server = app.listen(0);
    try {
      const { port } = server.address() as AddressInfo;
      return await fn(`http://127.0.0.1:${port}/api/v1/license`);
    } finally {
      server.close();
    }
  };
  const send = async (method: string, url: string, body?: unknown) => {
    const response = await fetch(url, {
      method,
      headers: { 'content-type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const text = await response.text();
    return { status: response.status, text, json: JSON.parse(text) as any };
  };
  const route = (path: string, body: unknown = {}) =>
    serve((url) => send('POST', `${url}/${path}`, body));
  const getRoute = (path: string) =>
    serve((url) => send('GET', `${url}/${path}`));

  /** The billing service's answer to a registration: signed over the challenge this install sent. */
  const registration =
    (id = INSTALL, token = REGISTRATION_TOKEN, key = privateKey) =>
    (request: Seen): Answer => ({
      status: 201,
      body: {
        installId: id,
        registrationToken: token,
        signature: sign(
          null,
          installSigningInput(id, String(request.body.challenge)),
          key,
        ).toString('base64url'),
      },
    });

  /** The install as it is once registered. */
  const registered = async (): Promise<void> => {
    await store.write(REGISTRATION_KEY, {
      installId: INSTALL,
      registrationToken: REGISTRATION_TOKEN,
    });
    await setInstallId(store, INSTALL);
  };
  const emailVerified = (expiresAt = new Date(Date.now() + 3600_000)) =>
    store.write(EMAIL_TOKEN_KEY, {
      emailToken: EMAIL_TOKEN,
      expiresAt: expiresAt.toISOString(),
    });
  const installed = async (...files: SignedLicense[]): Promise<void> => {
    await store.write(LICENSE_FILES_KEY, { licenses: files });
  };
  const subscriptionAnswer = (license: SignedLicense, seats = 25): Answer => ({
    status: 200,
    body: {
      status: 'active',
      plan: 'business_annual',
      seats,
      currentPeriodEnd: '2027-11-28T10:00:00.000Z',
      cancelAtPeriodEnd: false,
      renewalSeats: null,
      license,
      licenseExpiresAt: new Date(license.license.endDate).toISOString(),
    },
  });

  before(async () => {
    const pair = generateKeyPairSync('ed25519');
    privateKey = pair.privateKey;
    restoreKeys = useLicenseKeysForTesting([
      pair.publicKey.export({ format: 'pem', type: 'spki' }) as string,
    ]);
    const service = express();
    service.use(express.json());
    service.use((req, res) => {
      const seen: Seen = {
        method: req.method,
        path: req.path,
        body: (req.body ?? {}) as Record<string, unknown>,
        authorization: req.headers.authorization,
      };
      calls.push(seen);
      const entry = replies[`${req.method} ${req.path}`] ?? { status: 500 };
      const reply = typeof entry === 'function' ? entry(seen) : entry;
      if (reply.status === 204) res.status(204).end();
      else res.status(reply.status).json(reply.body ?? {});
    });
    billing = service.listen(0);
    billingUrl = `http://127.0.0.1:${(billing.address() as AddressInfo).port}`;
    previous = {
      address: process.env[PUBLIC_URL_ENV],
      billing: process.env[BILLING_URL_ENV],
    };
  });

  after(() => {
    restoreKeys();
    billing.close();
    for (const [name, value] of [
      [PUBLIC_URL_ENV, previous.address],
      [BILLING_URL_ENV, previous.billing],
    ] as const) {
      if (value === undefined) delete process.env[name];
      else process.env[name] = value;
    }
  });

  beforeEach(() => {
    process.env[PUBLIC_URL_ENV] = ADDRESS;
    process.env[BILLING_URL_ENV] = `${billingUrl}/`;
    store = new MemoryStore();
    caller = { userId: 'admin', orgId: 'org' };
    replies = {};
    calls = [];
    resetRefreshForTesting();
    sinon
      .stub(userAdminService, 'isUserOrgAdmin')
      .callsFake(async (userId: string) => userId === 'admin');
    setIdentityPort({ oldestOrgId: async () => null } as never);
  });

  afterEach(() => {
    sinon.restore();
    setIdentityPort();
    setUserRepository();
  });

  describe('registration', () => {
    it('registers on first use, binds the install ID, and never answers the token', async () => {
      replies['POST /v1/installs/register'] = registration();
      replies['POST /v1/installs/trial/start'] = {
        status: 202,
        body: { requestId: 'req_1', expiresAt: '2026-11-28T10:10:00.000Z' },
      };
      const first = await route('trial/start', { email: 'li@globex.com' });
      expect(first.status).to.equal(200);
      expect(first.json).to.deep.equal({
        requestId: 'req_1',
        expiresAt: '2026-11-28T10:10:00.000Z',
      });
      expect(first.text).to.not.include(REGISTRATION_TOKEN);
      expect(calls[0]).to.include({ path: '/v1/installs/register' });
      expect(calls[0]?.body.challenge).to.match(/^[A-Za-z0-9_-]{43}$/);
      expect(calls[1]?.body).to.deep.equal({
        registrationToken: REGISTRATION_TOKEN,
        email: 'li@globex.com',
      });
      expect(await installId(store)).to.equal(INSTALL);
      await route('trial/start', { email: 'li@globex.com' });
      expect(
        calls.filter((c) => c.path === '/v1/installs/register'),
      ).to.have.length(1);
    });

    it('refuses an install ID the billing service did not sign for this install, and keeps nothing', async () => {
      const elsewhere = generateKeyPairSync('ed25519').privateKey;
      const replayed = registration()({
        body: { challenge: 'the-challenge-another-install-sent' },
      } as unknown as Seen);
      const unsigned = registration()({ body: {} } as Seen).body as object;
      const forged: Reply[] = [
        // A stand-in for the billing service handing out an ID another install registered.
        replayed,
        registration(INSTALL, REGISTRATION_TOKEN, elsewhere),
        // Signed for this install, then another install's ID put in.
        (request) => ({
          status: 201,
          body: {
            ...(registration(OTHER_INSTALL)(request).body as object),
            installId: INSTALL,
          },
        }),
        { status: 201, body: { ...unsigned, signature: undefined } },
      ];
      for (const reply of forged) {
        replies['POST /v1/installs/register'] = reply;
        const answer = await route('email/start', { email: 'li@globex.com' });
        expect(answer.status).to.equal(502);
        expect(await store.read(REGISTRATION_KEY)).to.equal(null);
        expect(await installId(store)).to.equal(null);
      }
    });

    it('says which setting is missing in a build without a license public key, and keeps nothing', async () => {
      replies['POST /v1/installs/register'] = registration();
      const restore = useLicenseKeysForTesting([]);
      try {
        const answer = await route('email/start', { email: 'li@globex.com' });
        expect(answer.status).to.equal(400);
        expect(answer.json.code).to.equal('HTTP_LICENSE_NO_TRUSTED_KEY');
      } finally {
        restore();
      }
      expect(await store.read(REGISTRATION_KEY)).to.equal(null);
      expect(await installId(store)).to.equal(null);
    });

    it('sends a fresh challenge each time', async () => {
      await route('email/start', { email: 'li@globex.com' });
      await route('email/start', { email: 'li@globex.com' });
      const [first, second] = calls.map((c) => c.body.challenge);
      expect(first).to.be.a('string').and.not.equal(second);
    });

    it('keeps one registration when two first calls register at the same moment', async () => {
      let registrations = 0;
      replies['POST /v1/installs/register'] = (request) => {
        registrations += 1;
        return registration(
          registrations === 1 ? INSTALL : OTHER_INSTALL,
          `token-${String(registrations)}`,
        )(request);
      };
      replies['POST /v1/installs/email/start'] = {
        status: 202,
        body: { requestId: 'req_1', expiresAt: '2026-11-28T10:10:00.000Z' },
      };
      await Promise.all([
        route('email/start', { email: 'a@acme.com' }),
        route('email/start', { email: 'a@acme.com' }),
      ]);
      const used = calls
        .filter((c) => c.path === '/v1/installs/email/start')
        .map((c) => c.body.registrationToken);
      expect(new Set(used).size).to.equal(1);
      const kept = (await store.read(REGISTRATION_KEY)) as {
        installId: string;
        registrationToken: string;
      };
      expect(used[0]).to.equal(kept.registrationToken);
      expect(await installId(store)).to.equal(kept.installId);
    });

    it("gives an install refused another install's key the ID support asks for, and still refuses when it can't", async () => {
      const post = (license: SignedLicense) =>
        serve((url) => send('POST', url, { license }));
      const status = () => serve((url) => send('GET', url));
      const refusal = 'HTTP_LICENSE_WRONG_INSTALL';
      // The billing service can't be reached (it answers 500 here): the refusal is the same, with no ID to show yet.
      expect((await post(signed())).json.code).to.equal(refusal);
      expect((await status()).json.installId).to.equal(null);

      replies['POST /v1/installs/register'] = registration(OTHER_INSTALL);
      expect((await post(signed())).json.code).to.equal(refusal);
      expect((await status()).json.installId).to.equal(OTHER_INSTALL);
      // Any other refusal registers nothing.
      const seen = calls.length;
      await post(signed({ installId: OTHER_INSTALL, licensee: '' }));
      expect(calls).to.have.length(seen);
      // Support moved it: the key naming this install is accepted.
      const moved = await post(signed({ installId: OTHER_INSTALL }));
      expect(moved.status).to.equal(200);
      expect(moved.json.status.installId).to.equal(OTHER_INSTALL);
    });

    it("keeps the ID an install has when another install's key is pasted, even with its registration lost", async () => {
      await setInstallId(store, INSTALL);
      await installed(signed());
      replies['POST /v1/installs/register'] = registration(OTHER_INSTALL);
      const answer = await serve((url) =>
        send('POST', url, { license: signed({ installId: OTHER_INSTALL }) }),
      );
      expect(answer.json.code).to.equal('HTTP_LICENSE_WRONG_INSTALL');
      expect(calls).to.deep.equal([]);
      expect(await installId(store)).to.equal(INSTALL);
    });

    it('answers 502 unreachable when the billing service is down or fails, and keeps nothing', async () => {
      process.env[BILLING_URL_ENV] = 'http://127.0.0.1:9/';
      const down = await route('trial/start', { email: 'li@globex.com' });
      expect(down.status).to.equal(502);
      expect(down.json.reasonCode).to.equal('unreachable');
      process.env[BILLING_URL_ENV] = billingUrl;
      const failing = await route('trial/start', { email: 'li@globex.com' });
      expect(failing.status).to.equal(502);
      expect(failing.json.reasonCode).to.equal('unreachable');
      expect(await store.read(REGISTRATION_KEY)).to.equal(null);
    });
  });

  describe('trial', () => {
    beforeEach(registered);

    it('installs the trial key the code unlocks', async () => {
      const key = signed({ type: 'trial', seats: 100 });
      replies['POST /v1/installs/trial/verify'] = {
        status: 200,
        body: { license: key, expiresAt: key.license.endDate },
      };
      const answer = await route('trial/verify', {
        requestId: 'req_1',
        code: '193847',
      });
      expect(answer.status).to.equal(200);
      expect(answer.json.installed).to.equal(true);
      expect(answer.json.status.license.type).to.equal('trial');
      expect(calls[0]?.body).to.deep.equal({
        requestId: 'req_1',
        code: '193847',
      });
    });

    it('passes on which trial limit was hit, and a wrong code, with their reasons', async () => {
      replies['POST /v1/installs/trial/start'] = refusal(409, 'TRIAL_USED', {
        limit: 'domain',
      });
      const used = await route('trial/start', { email: 'li@globex.com' });
      expect(used.status).to.equal(409);
      expect(used.json.reasonCode).to.equal('domain_used');
      replies['POST /v1/installs/trial/verify'] = refusal(400, 'WRONG_CODE', {
        triesLeft: 4,
      });
      const wrong = await route('trial/verify', {
        requestId: 'req_1',
        code: '000000',
      });
      expect(wrong.status).to.equal(400);
      expect(wrong.json.reasonCode).to.equal('wrong_code');
    });

    it('refuses once any key was installed here, without asking the billing service', async () => {
      await installed(signed({ type: 'development', seats: 10 }));
      for (const [path, body] of [
        ['trial/start', { email: 'li@globex.com' }],
        ['trial/verify', { requestId: 'req_1', code: '193847' }],
      ] as const) {
        const answer = await route(path, body);
        expect(answer.status, path).to.equal(409);
        expect(answer.json.reasonCode).to.equal('install_licensed');
      }
      expect(calls).to.deep.equal([]);
    });

    it('refuses a key that fails verification and stores nothing', async () => {
      const { privateKey: other } = generateKeyPairSync('ed25519');
      replies['POST /v1/installs/trial/verify'] = {
        status: 200,
        body: { license: signed({ type: 'trial' }, other) },
      };
      const answer = await route('trial/verify', {
        requestId: 'req_1',
        code: '193847',
      });
      expect(answer.status).to.equal(400);
      expect(answer.json.code).to.equal('HTTP_LICENSE_BAD_SIGNATURE');
      expect(await store.read(LICENSE_FILES_KEY)).to.equal(null);
    });
  });

  describe('email check and development key', () => {
    beforeEach(registered);

    it('keeps the email token here and answers only until when the check holds', async () => {
      replies['POST /v1/installs/email/verify'] = {
        status: 200,
        body: {
          emailToken: EMAIL_TOKEN,
          expiresAt: '2026-11-28T11:00:00.000Z',
        },
      };
      const answer = await route('email/verify', {
        requestId: 'req_1',
        code: '482913',
      });
      expect(answer.status).to.equal(200);
      expect(answer.json).to.deep.equal({
        verified: true,
        expiresAt: '2026-11-28T11:00:00.000Z',
      });
      expect(
        ((await store.read(EMAIL_TOKEN_KEY)) as { emailToken: string })
          .emailToken,
      ).to.equal(EMAIL_TOKEN);
    });

    it('asks for the email check first, without calling the billing service', async () => {
      const none = await route('development', {});
      expect(none.status).to.equal(400);
      expect(none.json.reasonCode).to.equal('email_not_verified');
      await emailVerified(new Date(Date.now() - 1000));
      const lapsed = await route('checkout', {
        plan: 'business_annual',
        seats: 5,
      });
      expect(lapsed.json.reasonCode).to.equal('email_not_verified');
      expect(calls).to.deep.equal([]);
    });

    it('answers 400, never 401, when the billing service no longer accepts the email token', async () => {
      await emailVerified();
      replies['POST /v1/installs/development'] = refusal(
        401,
        'EMAIL_NOT_VERIFIED',
      );
      const answer = await route('development', {});
      expect(answer.status).to.equal(400);
      expect(answer.json.reasonCode).to.equal('email_not_verified');
    });

    it('installs the development key', async () => {
      await emailVerified();
      const first = signed({ type: 'development', seats: 10 });
      replies['POST /v1/installs/development'] = {
        status: 200,
        body: { license: first },
      };
      const answer = await route('development', { orgName: 'Initech' });
      expect(answer.status).to.equal(200);
      expect(answer.json.status.license.notForProduction).to.equal(true);
      expect(calls[0]?.body).to.deep.equal({
        registrationToken: REGISTRATION_TOKEN,
        emailToken: EMAIL_TOKEN,
        orgName: 'Initech',
      });
      expect(answer.text).to.not.include(EMAIL_TOKEN);
    });
  });

  describe('plans', () => {
    it('passes on the prices and the launch offer, and refuses an answer of the wrong shape', async () => {
      const prices = {
        plans: [
          { id: 'business_monthly', unitAmount: 2500, currency: 'usd' },
          { id: 'business_annual', unitAmount: 24000, currency: 'usd' },
        ],
        launchOffer: { percentOff: 30, endsAt: '2027-03-31T23:59:59.000Z' },
      };
      replies['GET /v1/plans'] = {
        status: 200,
        body: { ...prices, extra: 'dropped' },
      };
      const answer = await getRoute('plans');
      expect(answer.status).to.equal(200);
      expect(answer.json).to.deep.equal(prices);

      replies['GET /v1/plans'] = {
        status: 200,
        body: {
          plans: [{ id: 'business_annual', unitAmount: '240' }],
          launchOffer: null,
        },
      };
      expect((await getRoute('plans')).status).to.equal(502);

      replies['GET /v1/plans'] = {
        status: 200,
        body: {
          ...prices,
          launchOffer: { percentOff: 30, endsAt: 'not-a-date' },
        },
      };
      expect((await getRoute('plans')).status).to.equal(502);

      // Date.parse would accept both: one rolls over to March 2, the other has no timezone.
      for (const endsAt of ['2027-02-30T00:00:00Z', '2027-06-30T23:59:59']) {
        replies['GET /v1/plans'] = {
          status: 200,
          body: { ...prices, launchOffer: { percentOff: 30, endsAt } },
        };
        expect((await getRoute('plans')).status).to.equal(502);
      }
    });
  });

  describe('checkout', () => {
    const started = (
      url = `${billingUrl}/v1/checkouts/${CHECKOUT}/redirect`,
    ) => ({
      status: 201,
      body: {
        checkoutId: CHECKOUT,
        pollToken: POLL_TOKEN,
        url,
        expiresAt: '2026-11-28T11:00:00.000Z',
        launchOffer: true,
      },
    });
    beforeEach(async () => {
      await registered();
      await emailVerified();
    });

    it('keeps the poll token here and gives the browser only the redirect', async () => {
      replies['POST /v1/checkouts'] = started();
      const answer = await route('checkout', {
        plan: 'business_annual',
        seats: 25,
        orgName: 'Acme Corp',
      });
      expect(answer.status).to.equal(200);
      expect(answer.json).to.deep.equal({
        url: `${billingUrl}/v1/checkouts/${CHECKOUT}/redirect`,
        launchOffer: true,
      });
      expect(calls[0]?.body).to.deep.equal({
        registrationToken: REGISTRATION_TOKEN,
        emailToken: EMAIL_TOKEN,
        publicUrl: ADDRESS,
        returnUrl: `${ADDRESS}/workspace/license`,
        plan: 'business_annual',
        seats: 25,
        orgName: 'Acme Corp',
      });
      const kept = (await store.read(CHECKOUT_KEY)) as {
        checkouts: { checkoutId: string; pollToken: string }[];
      };
      expect(kept.checkouts[0]).to.include({
        checkoutId: CHECKOUT,
        pollToken: POLL_TOKEN,
      });
    });

    it('refuses a first purchase for fewer seats than the people already here', async () => {
      replies['POST /v1/checkouts'] = started();
      const buy = (seats: number) =>
        startCheckout(
          store,
          store.updateStored,
          { plan: 'business_annual', seats },
          async () => 40,
        );
      let error: unknown;
      await buy(39).catch((refused: unknown) => (error = refused));
      expect((error as BaseError).metadata?.reasonCode).to.equal(
        'seats_in_use',
      );
      // The route counts the people here itself.
      setIdentityPort({ oldestOrgId: async () => 'org' } as never);
      setUserRepository({ countLive: async () => 40 } as never);
      const answer = await route('checkout', {
        plan: 'business_annual',
        seats: 39,
      });
      expect(answer.status).to.equal(400);
      expect(calls).to.deep.equal([]);
      expect((await buy(40)).launchOffer).to.equal(true);
    });

    it('refuses a second purchase while a bought key runs, and in its grace until the subscription has ended', async () => {
      replies['POST /v1/checkouts'] = started();
      setIdentityPort({ oldestOrgId: async () => 'org' } as never);
      setUserRepository({ countLive: async () => 2 } as never);
      const order = { plan: 'business_annual', seats: 25 };
      const inAnHour = new Date(Date.now() + DAY_MS / 24)
        .toISOString()
        .replace(/\.\d+Z$/, 'Z');
      // The second one: bought while this server's clock is an hour behind.
      for (const key of [signed(), signed({ startDate: inAnHour })]) {
        await installed(key);
        const refused = await route('checkout', order);
        expect(refused.status).to.equal(409);
        expect(refused.json.reasonCode).to.equal('already_licensed');
      }
      await installed(signed());
      // Nor does a server clock that jumped past the key's end let one through: the key still runs by licence time.
      const mark = new Date().toISOString();
      await store.write(CLOCK_KEY, { at: mark, clock: mark });
      await licenseNow(store);
      let error: unknown;
      await startCheckout(
        store,
        store.updateStored,
        order,
        async () => 2,
        new Date(Date.now() + 40 * DAY_MS),
      ).catch((jumped: unknown) => (error = jumped));
      expect((error as BaseError).metadata?.reasonCode).to.equal(
        'already_licensed',
      );
      expect(calls).to.deep.equal([]);
      const day = (n: number) =>
        new Date(Date.now() + n * DAY_MS).toISOString().replace(/\.\d+Z$/, 'Z');
      const ended = signed({
        startDate: day(-31),
        issuedAt: day(-31),
        endDate: day(-1),
      });
      // One running for an address, beside it, changes nothing: the late payment can still come.
      await installed(ended, signed({ installId: undefined, url: ADDRESS }));
      const read = subscriptionAnswer(ended);
      for (const status of ['active', 'past_due']) {
        replies['GET /v1/subscription'] = {
          ...read,
          body: { ...(read.body as object), status },
        };
        const late = await route('checkout', order);
        expect(late.json.reasonCode, status).to.equal('already_licensed');
      }
      expect(calls.map((c) => c.method)).to.deep.equal(['GET', 'GET']);
      for (const over of [
        { ...read, body: { ...(read.body as object), status: 'canceled' } },
        refusal(410, 'LICENSE_REVOKED'),
        refusal(404, 'LICENSE_NOT_FOUND'),
      ]) {
        replies['GET /v1/subscription'] = over;
        expect((await route('checkout', order)).status).to.equal(200);
      }
      // A key made by hand for an address has no subscription behind it, so it does not stand in the way.
      store.data.delete(LICENSE_FILES_KEY);
      await installed(signed({ installId: undefined, url: ADDRESS }));
      expect((await route('checkout', order)).status).to.equal(200);
    });

    it('refuses a link that is not the billing service redirect, and keeps nothing', async () => {
      for (const url of [
        `http://elsewhere.test/v1/checkouts/${CHECKOUT}/redirect`,
        `https://pay.test/v1/checkouts/chk_another0000000000000/redirect`,
        `https://user:pass@pay.test/v1/checkouts/${CHECKOUT}/redirect`,
        // The right checkout on a host that is not the billing service.
        `https://elsewhere.test/v1/checkouts/${CHECKOUT}/redirect`,
      ]) {
        replies['POST /v1/checkouts'] = started(url);
        const answer = await route('checkout', {
          plan: 'business_monthly',
          seats: 5,
        });
        expect(answer.status, url).to.equal(502);
      }
      expect(await store.read(CHECKOUT_KEY)).to.equal(null);
    });

    it('asks for FRONTEND_PUBLIC_URL, and refuses seats or plans the billing service does not sell', async () => {
      delete process.env[PUBLIC_URL_ENV];
      replies['POST /v1/checkouts'] = started();
      const noAddress = await route('checkout', {
        plan: 'business_annual',
        seats: 5,
      });
      expect(noAddress.json.reasonCode).to.equal('no_address');
      // The buy form reads the prices when it opens, and hears it there.
      expect((await getRoute('plans')).json.reasonCode).to.equal('no_address');
      process.env[PUBLIC_URL_ENV] = ADDRESS;
      for (const body of [
        { plan: 'business_annual', seats: 1001 },
        { plan: 'enterprise_weekly', seats: 5 },
      ]) {
        expect((await route('checkout', body)).status).to.equal(400);
      }
      expect(calls.filter((c) => c.path === '/v1/checkouts')).to.have.length(0);
    });

    it('polls with the poll token, installs the paid key, checks in, and forgets the checkout', async () => {
      replies['POST /v1/checkouts'] = started();
      await route('checkout', { plan: 'business_annual', seats: 25 });
      replies[`GET /v1/checkouts/${CHECKOUT}`] = {
        status: 200,
        body: {
          status: 'open',
          license: null,
          emailedTo: null,
          revoked: false,
        },
      };
      const open = await route('checkout/poll', { checkoutId: CHECKOUT });
      expect(open.json).to.deep.equal({ checkout: 'open', emailedTo: null });
      const key = signed();
      replies[`GET /v1/checkouts/${CHECKOUT}`] = {
        status: 200,
        body: {
          status: 'paid',
          license: key,
          emailedTo: 'b***@acme.com',
          revoked: false,
        },
      };
      replies['POST /v1/licenses/activate'] = refusal(
        409,
        'LICENSE_SUPERSEDED',
      );
      const paid = await route('checkout/poll', { checkoutId: CHECKOUT });
      expect(paid.status).to.equal(200);
      expect(paid.json).to.include({
        checkout: 'paid',
        emailedTo: 'b***@acme.com',
      });
      expect(paid.json.status.license.type).to.equal('pro');
      expect(paid.text).to.not.include(POLL_TOKEN);
      const polls = calls.filter((c) => c.path === `/v1/checkouts/${CHECKOUT}`);
      expect(
        polls.every((c) => c.authorization === `Bearer ${POLL_TOKEN}`),
      ).to.equal(true);
      // The check-in runs after the answer; its refusal changes nothing.
      await new Promise((resolve) => setTimeout(resolve, 50));
      const checkIn = calls.find((c) => c.path === '/v1/licenses/activate');
      expect(checkIn?.body).to.deep.equal({
        license: key,
        registrationToken: REGISTRATION_TOKEN,
      });
      expect(
        ((await store.read(CHECKOUT_KEY)) as { checkouts: unknown[] })
          .checkouts,
      ).to.deep.equal([]);
    });

    it('answers refunded for a paid checkout whose key was revoked', async () => {
      replies['POST /v1/checkouts'] = started();
      await route('checkout', { plan: 'business_annual', seats: 25 });
      replies[`GET /v1/checkouts/${CHECKOUT}`] = {
        status: 200,
        body: { status: 'paid', license: null, emailedTo: null, revoked: true },
      };
      const answer = await route('checkout/poll', { checkoutId: CHECKOUT });
      expect(answer.json.checkout).to.equal('refunded');
      expect(await store.read(LICENSE_FILES_KEY)).to.equal(null);
    });

    it('answers no_checkout, without calling the billing service, for a checkout not started here', async () => {
      const answer = await route('checkout/poll', { checkoutId: CHECKOUT });
      expect(answer.status).to.equal(404);
      expect(answer.json.reasonCode).to.equal('no_checkout');
      expect(calls).to.deep.equal([]);
    });

    it('reports a return without payment with the poll token', async () => {
      replies['POST /v1/checkouts'] = started();
      await route('checkout', { plan: 'business_annual', seats: 25 });
      replies[`POST /v1/checkouts/${CHECKOUT}/events`] = { status: 204 };
      const answer = await route('checkout/returned', { checkoutId: CHECKOUT });
      expect(answer.status).to.equal(200);
      const event = calls.find((c) => c.path.endsWith('/events'));
      expect(event?.body).to.deep.equal({ type: 'returned' });
      expect(event?.authorization).to.equal(`Bearer ${POLL_TOKEN}`);
    });
  });

  describe('the subscription', () => {
    beforeEach(registered);

    it('answers no subscription, without calling the billing service, with no purchased key here', async () => {
      await installed(signed({ type: 'trial' }));
      const answer = await getRoute('subscription');
      expect(answer.json).to.deep.equal({
        subscription: null,
        revoked: false,
        keyUpdated: false,
      });
      expect(calls).to.deep.equal([]);
    });

    it('reads the status with the newest key as bearer, installs a newer key, and never answers the key', async () => {
      const older = signed({ issuedAt: '2026-01-01T00:00:00Z' });
      const current = signed();
      await installed(older, current);
      const fresh = signed({
        issuedAt: new Date().toISOString().replace(/\.\d+Z$/, 'Z'),
      });
      replies['GET /v1/subscription'] = subscriptionAnswer(fresh);
      replies['POST /v1/licenses/activate'] = { status: 200, body: {} };
      const answer = await getRoute('subscription');
      expect(answer.status).to.equal(200);
      expect(answer.json.keyUpdated).to.equal(true);
      expect(answer.json.subscription).to.deep.equal({
        status: 'active',
        plan: 'business_annual',
        seats: 25,
        currentPeriodEnd: '2027-11-28T10:00:00.000Z',
        cancelAtPeriodEnd: false,
        renewalSeats: null,
        licenseExpiresAt: new Date(fresh.license.endDate).toISOString(),
      });
      expect(answer.text).to.not.include(fresh.signature);
      expect(keyIn(calls[0]?.authorization)).to.deep.equal(current);
      const ids = (await installedLicenses(store)).map((l) => l.licenseId);
      expect(ids).to.include(fresh.license.licenseId);
    });

    it('passes on a seat charge that is not paid, or that none is, but only a link that is safe to open', async () => {
      const current = signed();
      await installed(current);
      const reply = subscriptionAnswer(current);
      for (const [paymentUrl, safe] of [
        ['https://invoice.stripe.com/i/1', true],
        ['javascript:alert(1)', false],
        ['http://invoice.stripe.com/i/1', false],
      ] as const) {
        const unpaidSeats = { seats: 30, paymentUrl };
        replies['GET /v1/subscription'] = {
          ...reply,
          body: { ...(reply.body as object), unpaidSeats },
        };
        const answer = await getRoute('subscription');
        expect(answer.json.subscription.unpaidSeats).to.deep.equal(
          safe ? unpaidSeats : undefined,
        );
      }
      replies['GET /v1/subscription'] = {
        ...reply,
        body: { ...(reply.body as object), unpaidSeats: null },
      };
      const { json } = await getRoute('subscription');
      expect(json.subscription.unpaidSeats).to.equal(null);
    });

    it('says revoked, and installs nothing, when the billing service answers 410', async () => {
      await installed(signed());
      replies['GET /v1/subscription'] = refusal(410, 'LICENSE_REVOKED');
      const answer = await getRoute('subscription');
      expect(answer.json).to.deep.equal({
        subscription: null,
        revoked: true,
        keyUpdated: false,
      });
    });

    it('changes seats and installs the new key', async () => {
      const current = signed();
      await installed(current);
      const more = signed({
        seats: 30,
        issuedAt: new Date().toISOString().replace(/\.\d+Z$/, 'Z'),
      });
      replies['GET /v1/subscription'] = subscriptionAnswer(current);
      replies['POST /v1/subscription/seats'] = subscriptionAnswer(more, 30);
      replies['POST /v1/licenses/activate'] = { status: 200, body: {} };
      const answer = await route('subscription/seats', {
        seats: 30,
        paidSeats: 25,
      });
      expect(answer.status).to.equal(200);
      expect(answer.json.subscription.seats).to.equal(30);
      expect(answer.json.status.license.seats).to.equal(30);
      expect(calls[1]?.body).to.deep.equal({
        registrationToken: REGISTRATION_TOKEN,
        seats: 30,
        paidSeats: 25,
      });
      expect(keyIn(calls[1]?.authorization)).to.deep.equal(current);
    });

    it('answers when fewer seats start; the key and its seats stay until then', async () => {
      const current = signed();
      await installed(current);
      const later = subscriptionAnswer(current);
      replies['GET /v1/subscription'] = later;
      replies['POST /v1/subscription/seats'] = {
        ...later,
        body: { ...(later.body as object), renewalSeats: 10 },
      };
      replies['POST /v1/licenses/activate'] = { status: 200, body: {} };
      const answer = await route('subscription/seats', { seats: 10 });
      expect(answer.status).to.equal(200);
      expect(answer.json.subscription).to.include({
        seats: 25,
        renewalSeats: 10,
      });
      expect(answer.json).to.include({ alreadyInstalled: true });
      expect(answer.json.status.license.seats).to.equal(25);
    });

    it('never registers again to change seats or open the portal: a new ID would stop every key here', async () => {
      await installed(signed());
      await store.write(REGISTRATION_KEY, null);
      replies['POST /v1/installs/register'] = registration(OTHER_INSTALL);
      for (const path of ['subscription/seats', 'subscription/portal']) {
        const answer = await route(path, { seats: 30 });
        expect(answer.status, path).to.equal(409);
        expect(answer.json.message).to.include('registration');
      }
      expect(calls).to.deep.equal([]);
      expect(await installId(store)).to.equal(INSTALL);
    });

    it('refuses fewer seats than people already hold, and changes nothing', async () => {
      const current = signed();
      await installed(current);
      replies['GET /v1/subscription'] = subscriptionAnswer(current);
      let error: unknown;
      try {
        await changeSeats(store, { seats: 3 }, async () => 4);
      } catch (refused) {
        error = refused;
      }
      expect((error as BaseError).metadata?.reasonCode).to.equal(
        'seats_in_use',
      );
      expect(calls.map((c) => c.method)).to.deep.equal(['GET']);
    });

    it('refuses fewer seats on a cancelled subscription, and still sells more', async () => {
      const current = signed();
      await installed(current);
      const read = subscriptionAnswer(current);
      replies['GET /v1/subscription'] = {
        ...read,
        body: { ...(read.body as object), cancelAtPeriodEnd: true },
      };
      replies['POST /v1/subscription/seats'] = subscriptionAnswer(current, 30);
      const fewer = await route('subscription/seats', { seats: 10 });
      expect(fewer.status).to.equal(409);
      expect(fewer.json.reasonCode).to.equal('subscription_cancelled');
      expect(calls.map((c) => c.method)).to.deep.equal(['GET']);
      // The subscription has 10 by now, though the key held still says 25: 20 is more, not fewer.
      replies['GET /v1/subscription'] = {
        ...read,
        body: { ...(read.body as object), cancelAtPeriodEnd: true, seats: 10 },
      };
      // With 22 people it is still let through, as any seats added are.
      calls = [];
      await changeSeats(store, { seats: 20, paidSeats: 10 }, async () => 22);
      expect(calls.map((c) => c.method)).to.deep.equal(['GET', 'POST']);
      expect(
        (await route('subscription/seats', { seats: 30, paidSeats: 10 }))
          .status,
      ).to.equal(200);
    });

    it('leaves the count the admin was shown to the billing service to check, even for what looks like fewer', async () => {
      const current = signed();
      await installed(current);
      // 25 were shown; a waiting decrease to 5 has started since, which only the billing service knows yet.
      replies['GET /v1/subscription'] = subscriptionAnswer(current);
      replies['POST /v1/subscription/seats'] = refusal(
        409,
        'PAID_SEATS_CHANGED',
      );
      const answer = await route('subscription/seats', {
        seats: 10,
        paidSeats: 25,
      });
      expect(answer.status).to.equal(409);
      expect(answer.json.reasonCode).to.equal('paid_seats_changed');
      expect(calls[1]?.body).to.include({ seats: 10, paidSeats: 25 });
    });

    it('keeps the seats paid for, to take a decrease back, with more people here than seats', async () => {
      await installed(signed());
      replies['GET /v1/subscription'] = subscriptionAnswer(signed());
      replies['POST /v1/subscription/seats'] = subscriptionAnswer(signed());
      await changeSeats(store, { seats: 25 }, async () => 30);
      expect(calls[1]?.body).to.deep.equal({
        registrationToken: REGISTRATION_TOKEN,
        seats: 25,
      });
    });

    it('passes on a declined pro-rata charge', async () => {
      await installed(signed());
      replies['GET /v1/subscription'] = subscriptionAnswer(signed());
      replies['POST /v1/subscription/seats'] = refusal(402, 'PAYMENT_FAILED');
      const answer = await route('subscription/seats', {
        seats: 30,
        paidSeats: 25,
      });
      expect(answer.status).to.equal(402);
      expect(answer.json.reasonCode).to.equal('payment_failed');
    });

    it('answers with the page to finish a charge on, and never with one that is not https', async () => {
      await installed(signed());
      replies['GET /v1/subscription'] = subscriptionAnswer(signed());
      const unpaid = (paymentUrl: string) =>
        refusal(402, 'PAYMENT_FAILED', { paymentUrl });
      const more = { seats: 30, paidSeats: 25 };
      const paymentUrl = 'https://invoice.stripe.com/i/acct_1/live_abc';
      replies['POST /v1/subscription/seats'] = unpaid(paymentUrl);
      const answer = await route('subscription/seats', more);
      expect(answer.status).to.equal(200);
      expect(answer.json).to.deep.equal({ paymentUrl });

      // Nor a link to the billing service's own origin without https, which its other links may be.
      const base =
        process.env.PIPESHUB_BILLING_URL ?? 'https://pay.pipeshub.com';
      for (const unsafe of [
        'javascript:alert(1)',
        `blob:${base}/x`,
        'http://invoice.stripe.com/i/1',
      ]) {
        replies['POST /v1/subscription/seats'] = unpaid(unsafe);
        const refused = await route('subscription/seats', more);
        expect(refused.status, unsafe).to.equal(402);
        expect(JSON.stringify(refused.json)).to.not.include(unsafe);
      }
    });

    it('answers the billing portal link, and refuses one that is not https', async () => {
      await installed(signed());
      replies['POST /v1/subscription/portal'] = {
        status: 200,
        body: { url: 'https://billing.stripe.com/p/session/abc' },
      };
      const answer = await route('subscription/portal');
      expect(answer.json).to.deep.equal({
        url: 'https://billing.stripe.com/p/session/abc',
      });
      expect(calls[0]?.body).to.deep.equal({
        registrationToken: REGISTRATION_TOKEN,
        returnUrl: `${ADDRESS}/workspace/license`,
      });
      replies['POST /v1/subscription/portal'] = {
        status: 200,
        body: { url: 'http://billing.example/p/session/abc' },
      };
      expect((await route('subscription/portal')).status).to.equal(502);
    });
  });

  describe('the daily refresh', () => {
    beforeEach(registered);
    const install = (files: unknown[]) => async (key: unknown) => {
      files.push(key);
    };

    it('does nothing without a purchased key', async () => {
      await installed(signed({ type: 'trial' }));
      const outcome = await refreshSubscriptionIfDue(store, install([]));
      expect(outcome).to.deep.equal({ outcome: 'none' });
      expect(calls).to.deep.equal([]);
    });

    it('installs a newer key once a day, and asks again only when due', async () => {
      await installed(signed());
      const fresh = signed({
        issuedAt: new Date().toISOString().replace(/\.\d+Z$/, 'Z'),
      });
      replies['GET /v1/subscription'] = subscriptionAnswer(fresh);
      const got: unknown[] = [];
      const now = new Date();
      expect(
        await refreshSubscriptionIfDue(store, install(got), now),
      ).to.deep.equal({
        outcome: 'installed',
      });
      expect(got).to.deep.equal([fresh]);
      expect(
        (
          await refreshSubscriptionIfDue(
            store,
            install(got),
            new Date(now.getTime() + 60_000),
          )
        ).outcome,
      ).to.equal('notDue');
      expect(
        (
          await refreshSubscriptionIfDue(
            store,
            install(got),
            new Date(now.getTime() + DAY_MS),
          )
        ).outcome,
      ).to.equal('installed');
    });

    it('stops asking about a revoked key, which runs out on its own', async () => {
      await installed(signed());
      replies['GET /v1/subscription'] = refusal(410, 'LICENSE_REVOKED');
      const now = new Date();
      expect(
        (await refreshSubscriptionIfDue(store, install([]), now)).outcome,
      ).to.equal('revoked');
      expect(
        (
          await refreshSubscriptionIfDue(
            store,
            install([]),
            new Date(now.getTime() + 2 * DAY_MS),
          )
        ).outcome,
      ).to.equal('revokedEarlier');
      expect(calls).to.have.length(1);
      expect(await installedLicenses(store)).to.have.length(1);
    });

    it('takes a key signed for an order paid another way as having no subscription, not as a failure', async () => {
      await installed(signed());
      replies['GET /v1/subscription'] = refusal(404, 'LICENSE_NOT_FOUND');
      expect(
        (await refreshSubscriptionIfDue(store, install([]), new Date()))
          .outcome,
      ).to.equal('none');
    });

    it('keeps the key held when the billing service fails, and tries again an hour later', async () => {
      await installed(signed());
      const now = new Date();
      const failed = await refreshSubscriptionIfDue(store, install([]), now);
      expect(failed.outcome).to.equal('failed');
      expect(
        (
          await refreshSubscriptionIfDue(
            store,
            install([]),
            new Date(now.getTime() + REFRESH_RETRY_MS - 1),
          )
        ).outcome,
      ).to.equal('notDue');
      replies['GET /v1/subscription'] = subscriptionAnswer(
        (await installedLicenses(store))[0]!.file,
      );
      expect(
        (
          await refreshSubscriptionIfDue(
            store,
            install([]),
            new Date(now.getTime() + REFRESH_RETRY_MS),
          )
        ).outcome,
      ).to.equal('unchanged');
    });
  });

  it('a new install learns within seconds that it needs no upgrade grace, not at the next five-minute check', async () => {
    const clock = sinon.useFakeTimers({
      now: Date.now(),
      toFake: ['Date', 'setInterval', 'clearInterval'],
    });
    const settle = () =>
      new Promise<void>((resolve) => setTimeout(resolve, 50));
    try {
      // The first check fails, so no upgrade record is written: it goes on looking.
      const read = sinon.stub(store, 'read').rejects(new Error('not up yet'));
      startLicenseCheck(store);
      await settle();
      clock.tick(FIRST_REPORT_RECHECK_MS);
      await settle();
      read.restore();
      clock.tick(FIRST_REPORT_RECHECK_MS);
      await settle();
      expect((await licenseStatus(store)).upgradeGrace).to.deep.include({
        affected: null,
      });
      // The connectors start after this process, and report.
      await store.write(INSTALL_AFFECTED_KEY, {
        affected: false,
        checkedAt: new Date().toISOString(),
      });
      clock.tick(FIRST_REPORT_RECHECK_MS);
      await settle();
      expect((await licenseStatus(store)).upgradeGrace).to.deep.equal({
        endsAt: null,
        affected: false,
      });
      // It has its answer: only the regular check goes on.
      clock.tick(FIRST_REPORT_RECHECK_MS);
      await settle();
      expect(clock.countTimers()).to.equal(1);
    } finally {
      stopLicenseCheck();
      clock.restore();
    }
  });

  describe('a purchase whose buyer never came back', () => {
    const PAID = `/v1/checkouts/${CHECKOUT}`;
    const NOW = new Date();
    const started = (ageMs: number) =>
      store.write(CHECKOUT_KEY, {
        checkouts: [
          {
            checkoutId: CHECKOUT,
            pollToken: POLL_TOKEN,
            startedAt: new Date(NOW.getTime() - ageMs).toISOString(),
          },
        ],
      });
    const answer = (status: string, license: unknown = null): Answer => ({
      status: 200,
      body: { status, license, emailedTo: null, revoked: false },
    });
    const polls = (): number => calls.filter((c) => c.path === PAID).length;
    const collect = (after = 0): Promise<void> =>
      collectPurchases(store, new Date(NOW.getTime() + after));
    beforeEach(registered);

    it('installs its key at the next check once paid, and still answers a buyer who comes back days later', async () => {
      await started(60_000);
      replies[`GET ${PAID}`] = answer('open');
      await collect();
      expect(await installedLicenses(store)).to.deep.equal([]);
      const key = signed();
      replies[`GET ${PAID}`] = answer('paid', key);
      await collect(5 * 60_000);
      expect((await installedLicenses(store)).map((l) => l.file)).to.deep.equal(
        [key],
      );
      await collect(5 * DAY_MS);
      expect(polls()).to.equal(2);
      // The return page, open since the bank debit was started, asks again.
      const back = await route('checkout/poll', { checkoutId: CHECKOUT });
      expect([back.status, back.json.checkout]).to.deep.equal([200, 'paid']);
      expect(await store.read(CHECKOUT_KEY)).to.deep.equal({ checkouts: [] });
    });

    it('waits for a bank debit once an hour, and gives up after two weeks', async () => {
      await started(DAY_MS);
      replies[`GET ${PAID}`] = answer('processing');
      await collect();
      await collect(5 * 60_000);
      expect(polls()).to.equal(1);
      await collect(REFRESH_RETRY_MS);
      expect(polls()).to.equal(2);
      await collect(COLLECT_FOR_MS);
      expect(polls()).to.equal(2);
    });

    it('stops asking about one that closed unpaid', async () => {
      await started(60_000);
      replies[`GET ${PAID}`] = answer('expired');
      await collect();
      await collect(5 * 60_000);
      expect(polls()).to.equal(1);
    });

    it('keeps the checkout when the billing service fails or its key is refused, and tries again an hour later', async () => {
      await started(60_000);
      await collect();
      await collect(5 * 60_000);
      expect(polls()).to.equal(1);
      replies[`GET ${PAID}`] = answer(
        'paid',
        signed({}, generateKeyPairSync('ed25519').privateKey),
      );
      await collect(REFRESH_RETRY_MS);
      expect(await installedLicenses(store)).to.deep.equal([]);
      const key = signed();
      replies[`GET ${PAID}`] = answer('paid', key);
      await collect(2 * REFRESH_RETRY_MS);
      expect(await installedLicenses(store)).to.have.length(1);
    });

    it('calls nobody when no purchase was started here', async () => {
      await collect();
      expect(calls).to.deep.equal([]);
    });
  });

  it('refuses anyone who is not an admin, on every route, without calling the billing service', async () => {
    caller = { userId: 'member', orgId: 'org' };
    for (const [method, path, body] of [
      ['POST', 'trial/start', { email: 'admin@example.com' }],
      ['POST', 'trial/verify', { requestId: 'req_1', code: '123456' }],
      ['POST', 'email/start', { email: 'admin@example.com' }],
      ['POST', 'email/verify', { requestId: 'req_1', code: '123456' }],
      ['POST', 'development', {}],
      ['POST', 'checkout', { plan: 'business_annual', seats: 10 }],
      ['POST', 'checkout/poll', { checkoutId: CHECKOUT }],
      ['POST', 'checkout/returned', { checkoutId: CHECKOUT }],
      ['GET', 'subscription', undefined],
      ['POST', 'subscription/seats', { seats: 10 }],
      ['POST', 'subscription/portal', {}],
    ] as const) {
      const answer = await serve((url) => send(method, `${url}/${path}`, body));
      expect(answer.status, path).to.equal(403);
    }
    expect(calls).to.deep.equal([]);
    expect(store.data.size).to.equal(0);
  });

  it('never stores a credential where a route answer or the stored key files could show it', async () => {
    await registered();
    await emailVerified();
    const text = store.text();
    expect(text).to.include(REGISTRATION_TOKEN);
    expect(text).to.include(EMAIL_TOKEN);
    // Only under their own keys.
    const files = JSON.stringify(await store.read(LICENSE_FILES_KEY));
    expect(files).to.not.include(REGISTRATION_TOKEN);
  });
});
