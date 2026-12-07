// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import 'reflect-metadata';
import axios from 'axios';
import { expect } from 'chai';
import { generateKeyPairSync, randomUUID, sign, type KeyObject } from 'crypto';
import express from 'express';
import { Container } from 'inversify';
import type { Server } from 'http';
import type { AddressInfo } from 'net';
import sinon from 'sinon';
import { PUBLIC_URL_ENV } from '../../../../src/ee/modules/license/license-binding';
import {
  createLicenseRouter,
  encryptedLicenseStore,
  encryptedUpdate,
} from '../../../../src/ee/modules/license/license-boot';
import { licenseSigningInput } from '../../../../src/ee/modules/license/license-codec';
import { useLicenseKeysForTesting } from '../../../../src/ee/modules/license/license-keys';
import {
  CHECKOUT_KEY,
  forgetCheckout,
  INSTALL_ID_KEY,
  metricsConfigReader,
  PROCUREMENT_API_URL_ENV,
  startCheckout as beginCheckout,
} from '../../../../src/ee/modules/license/license-procurement';
import {
  LICENSE_FILES_KEY,
  UPGRADE_KEY,
  type LicenseStore,
} from '../../../../src/ee/modules/license/license.service';
import {
  LICENSE_FORMAT,
  type LicensePayload,
  type SignedLicense,
} from '../../../../src/ee/modules/license/license.types';
import { BaseError } from '../../../../src/libs/errors/base.error';
import { xssSanitizationMiddleware } from '../../../../src/libs/middlewares/xss-sanitization.middleware';
import { setIdentityPort } from '../../../../src/libs/repositories/identity';
import { configPaths } from '../../../../src/modules/configuration_manager/paths/paths';
import * as userAdminService from '../../../../src/modules/user_management/services/user-admin.service';

const DAY_MS = 24 * 60 * 60 * 1000;
const ADDRESS = 'https://search.procurement.test';
const UUID =
  /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const CLAIM_TOKEN = 'claim_token_never_leaves_the_server';

/** Encryption with a fresh IV each time, like the real one: the same JSON never encrypts to the same text twice. */
const ivEncryption = {
  encrypt: (text: string): string => `iv:${randomUUID()}:${text}`,
  decrypt: (text: string): string => {
    if (!text.startsWith('iv:')) throw new Error('not encrypted');
    return text.slice(3 + 36 + 1);
  },
};

/**
 * The configuration store in memory, as the routes use it: encrypted values,
 * and compare-and-set on the stored text. `hold` pauses reads of a key so a
 * test can line up requests that run at the same moment.
 */
class MemoryStore implements LicenseStore {
  data = new Map<string, string>();
  private held: {
    key: string;
    count: number;
    lastInFirstOut: boolean;
    waiting: (() => void)[];
  } | null = null;
  private readonly kv = {
    get: async <T>(key: string): Promise<T | null> => {
      await this.wait(key);
      return (this.data.get(key) ?? null) as T | null;
    },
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
  readonly update = encryptedUpdate(this.kv, ivEncryption);
  read(key: string): Promise<unknown> {
    return this.inner.read(key);
  }
  write(key: string, value: unknown): Promise<void> {
    return this.inner.write(key, value);
  }
  /** The next `count` reads of `key` wait until all have arrived, then go on together, oldest or newest first. */
  hold(key: string, count: number, lastInFirstOut = false): void {
    this.held = { key, count, lastInFirstOut, waiting: [] };
  }
  private async wait(key: string): Promise<void> {
    const held = this.held;
    if (!held || held.key !== key || held.count === 0) return;
    held.count -= 1;
    await new Promise<void>((resolve) => {
      held.waiting.push(resolve);
      if (held.count === 0) {
        this.held = null;
        const order = held.lastInFirstOut
          ? [...held.waiting].reverse()
          : held.waiting;
        order.forEach((go) => go());
      }
    });
  }
}

/** Encryption as the store applies it, reduced to a marker: anything without it fails to decrypt, like a value from before encryption. */
const encryption = {
  decrypt(value: string): string {
    if (!value.startsWith('enc:')) throw new Error('not encrypted');
    return value.slice(4);
  },
};
const encrypted = (value: unknown): string => `enc:${JSON.stringify(value)}`;

/** The key-value store's `get` for the metrics key only. */
const fakeKv = (value: () => string | null, down: () => boolean) => ({
  get: async <T>(key: string): Promise<T | null> => {
    if (down()) throw new Error('key-value store unavailable');
    return (key === configPaths.metricsCollection ? value() : null) as T | null;
  },
});

/** What the fake procurement site answers next, per path; the default is a 500. A function may take its time. */
type Answer = { status: number; body: unknown; location?: string };
type Reply =
  | Answer
  | ((body: Record<string, unknown>) => Answer | Promise<Answer>);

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

describe('licence: trial and purchase through the procurement site', () => {
  let privateKey: KeyObject;
  let otherKey: KeyObject;
  let restoreKeys: () => void;
  let previous: Record<string, string | undefined>;
  let store: MemoryStore;
  /** The usage-metrics value as kept in the key-value store; `kvDown` makes every read throw. */
  let metricsValue: string | null;
  let kvDown: boolean;
  let caller: Record<string, unknown>;
  let replies: Record<string, Reply>;
  let calls: { path: string; body: Record<string, unknown> }[];
  let procurement: Server;
  let procurementUrl: string;

  const signed = (
    overrides: Partial<LicensePayload> = {},
    key: KeyObject = privateKey,
  ): SignedLicense => {
    const now = new Date();
    const license: LicensePayload = {
      version: 1,
      licenseId: 'lic_procurement_test',
      licensee: 'Example Labs',
      type: 'trial',
      seats: 100,
      features: ['permissionSync'],
      startDate: now.toISOString(),
      endDate: new Date(now.getTime() + 14 * DAY_MS).toISOString(),
      issuedAt: now.toISOString(),
      ...overrides,
    };
    return {
      format: LICENSE_FORMAT,
      keyId: 'test-key',
      license,
      signature: sign(null, licenseSigningInput(license), key).toString(
        'base64url',
      ),
    };
  };

  const serve = async <T>(fn: (url: string) => Promise<T>): Promise<T> => {
    const app = express();
    app.use(express.json());
    app.use(xssSanitizationMiddleware);
    const container = new Container();
    container.bind('AuthMiddleware').toConstantValue({
      authenticate(req: any, _res: unknown, next: () => void) {
        req.user = caller;
        next();
      },
    } as never);
    app.use(
      '/api/v1/license',
      createLicenseRouter(
        container,
        store,
        metricsConfigReader(
          fakeKv(
            () => metricsValue,
            () => kvDown,
          ),
          encryption,
        ),
        store.update,
      ),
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
  const post = async (url: string, body: unknown) => {
    const response = await fetch(url, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify(body),
    });
    const text = await response.text();
    return { status: response.status, text, json: JSON.parse(text) as any };
  };
  const route = (path: string, body: unknown) =>
    serve((url) => post(`${url}/${path}`, body));

  before(async () => {
    const pair = generateKeyPairSync('ed25519');
    privateKey = pair.privateKey;
    otherKey = generateKeyPairSync('ed25519').privateKey;
    restoreKeys = useLicenseKeysForTesting([
      pair.publicKey.export({ format: 'pem', type: 'spki' }),
    ]);
    const site = express();
    site.use(express.json());
    site.post(/^\/api\/install\/v1\/.+/, async (req, res) => {
      const path = req.path.replace('/api/install/v1/', '');
      calls.push({ path, body: req.body as Record<string, unknown> });
      const entry = replies[path] ?? { status: 500, body: {} };
      const reply =
        typeof entry === 'function'
          ? await entry(req.body as Record<string, unknown>)
          : entry;
      if (reply.location) res.location(reply.location);
      res.status(reply.status).json(reply.body);
    });
    procurement = site.listen(0);
    procurementUrl = `http://127.0.0.1:${(procurement.address() as AddressInfo).port}/`;
    previous = {
      address: process.env[PUBLIC_URL_ENV],
      procurement: process.env[PROCUREMENT_API_URL_ENV],
    };
  });

  after(() => {
    restoreKeys();
    procurement.close();
    for (const [name, value] of [
      [PUBLIC_URL_ENV, previous.address],
      [PROCUREMENT_API_URL_ENV, previous.procurement],
    ] as const) {
      if (value === undefined) delete process.env[name];
      else process.env[name] = value;
    }
  });

  beforeEach(() => {
    process.env[PUBLIC_URL_ENV] = ADDRESS;
    process.env[PROCUREMENT_API_URL_ENV] = procurementUrl;
    store = new MemoryStore();
    metricsValue = null;
    kvDown = false;
    caller = { userId: 'admin', orgId: 'org' };
    replies = {};
    calls = [];
    sinon
      .stub(userAdminService, 'isUserOrgAdmin')
      .callsFake(async (userId: string) => userId === 'admin');
    setIdentityPort({ oldestOrgId: async () => null } as never);
  });

  afterEach(() => {
    sinon.restore();
    setIdentityPort();
  });

  describe('trial/start', () => {
    it('sends the email, the web address and an install id made once, and answers the request id', async () => {
      replies['trial/start'] = {
        status: 200,
        body: { requestId: 'req_1', expiresAt: '2026-11-28T12:10:00.000Z' },
      };
      const first = await route('trial/start', { email: 'admin@example.com' });
      expect(first.status).to.equal(200);
      expect(first.json).to.deep.equal({
        requestId: 'req_1',
        expiresAt: '2026-11-28T12:10:00.000Z',
      });
      expect(calls[0]?.body).to.include({
        email: 'admin@example.com',
        installUrl: ADDRESS,
      });
      const id = calls[0]?.body.installId as string;
      expect(id).to.match(UUID);
      expect(await store.read(INSTALL_ID_KEY)).to.equal(id);
      await route('trial/start', { email: 'admin@example.com' });
      expect(calls[1]?.body.installId).to.equal(id);
    });

    it("uses the install's existing usage-metrics id, encrypted or kept from before encryption", async () => {
      replies['trial/start'] = {
        status: 200,
        body: { requestId: 'req_1', expiresAt: 'x' },
      };
      for (const value of [
        encrypted({ installId: 'existing-install-id' }),
        JSON.stringify({ installId: 'existing-install-id' }),
      ]) {
        store = new MemoryStore();
        metricsValue = value;
        await route('trial/start', { email: 'admin@example.com' });
        expect(calls.at(-1)?.body.installId).to.equal('existing-install-id');
        expect(await store.read(INSTALL_ID_KEY)).to.equal(
          'existing-install-id',
        );
      }
    });

    it('makes a new id when the metrics config has no install id', async () => {
      metricsValue = encrypted({ enableMetricCollection: 'false' });
      replies['trial/start'] = {
        status: 200,
        body: { requestId: 'req_1', expiresAt: 'x' },
      };
      await route('trial/start', { email: 'admin@example.com' });
      expect(calls[0]?.body.installId).to.match(UUID);
    });

    it('sends one id from two first calls made at the same moment', async () => {
      replies['trial/start'] = {
        status: 200,
        body: { requestId: 'req_1', expiresAt: 'x' },
      };
      // Both read "no id yet" before either keeps one.
      store.hold(INSTALL_ID_KEY, 2);
      const answers = await Promise.all([
        route('trial/start', { email: 'admin@example.com' }),
        route('trial/start', { email: 'admin@example.com' }),
      ]);
      expect(answers.map((a) => a.status)).to.deep.equal([200, 200]);
      const kept = await store.read(INSTALL_ID_KEY);
      expect(kept).to.match(UUID);
      expect(calls.map((c) => c.body.installId)).to.deep.equal([kept, kept]);
    });

    for (const [name, body] of [
      ['no request id', { expiresAt: 'x' }],
      ['an empty body', {}],
      ['a request id the code form cannot send back', { requestId: 'a b', expiresAt: 'x' }],
      ['no expiry', { requestId: 'req_1' }],
    ] as const) {
      it(`answers 502 unreachable for a code sent with ${name}`, async () => {
        replies['trial/start'] = { status: 200, body };
        const answer = await route('trial/start', {
          email: 'admin@example.com',
        });
        expect(answer.status).to.equal(502);
        expect(answer.json.reasonCode).to.equal('unreachable');
      });
    }

    it('calls the site through the default axios instance, which logs each call, and never follows a redirect', async () => {
      const seen: string[] = [];
      const hook = axios.interceptors.request.use((config) => {
        seen.push(config.url ?? '');
        return config;
      });
      try {
        replies['trial/start'] = {
          status: 302,
          body: {},
          location: '/api/install/v1/followed',
        };
        replies.followed = {
          status: 200,
          body: { requestId: 'req_1', expiresAt: 'x' },
        };
        const answer = await route('trial/start', {
          email: 'admin@example.com',
        });
        expect(answer.status).to.equal(502);
        expect(answer.json.reasonCode).to.equal('unreachable');
        expect(calls.map((c) => c.path)).to.deep.equal(['trial/start']);
        expect(seen).to.deep.equal([
          `${procurementUrl}api/install/v1/trial/start`,
        ]);
      } finally {
        axios.interceptors.request.eject(hook);
      }
    });

    it('fails, and keeps no id, when the metrics config cannot be read', async () => {
      kvDown = true;
      for (const [path, body] of [
        ['trial/start', { email: 'admin@example.com' }],
        ['checkout', { email: 'admin@example.com', seats: 10 }],
      ] as const) {
        expect((await route(path, body)).status, path).to.equal(500);
      }
      expect(await store.read(INSTALL_ID_KEY)).to.equal(null);
      expect(calls).to.deep.equal([]);
    });

    for (const reason of [
      'domain_used',
      'email_used',
      'install_used',
      'install_licensed',
    ]) {
      it(`passes on a 409 ${reason} with its reason and message`, async () => {
        replies['trial/start'] = {
          status: 409,
          body: { reason, message: 'Plain words for the admin.' },
        };
        const answer = await route('trial/start', {
          email: 'admin@example.com',
        });
        expect(answer.status).to.equal(409);
        expect(answer.json).to.include({
          reasonCode: reason,
          message: 'Plain words for the admin.',
        });
      });
    }

    it('passes on a 422 for a disposable address', async () => {
      replies['trial/start'] = {
        status: 422,
        body: { reason: 'disposable_email', message: 'Use a work address.' },
      };
      const answer = await route('trial/start', {
        email: 'someone@mailinator.com',
      });
      expect(answer.status).to.equal(422);
      expect(answer.json).to.include({ reasonCode: 'disposable_email' });
    });

    it('refuses a malformed email without calling the site', async () => {
      for (const email of [
        'not-an-email',
        '',
        42,
        'a'.repeat(250) + '@x.com',
      ]) {
        expect((await route('trial/start', { email })).status).to.equal(400);
      }
      expect(calls).to.deep.equal([]);
    });

    it('refuses once any key was installed here, without calling the site', async () => {
      await store.write(LICENSE_FILES_KEY, { licenses: [signed()] });
      const answer = await route('trial/start', { email: 'admin@example.com' });
      expect(answer.status).to.equal(409);
      expect(answer.json.reasonCode).to.equal('install_licensed');
      expect(calls).to.deep.equal([]);
    });

    it('asks for FRONTEND_PUBLIC_URL when it is not set', async () => {
      delete process.env[PUBLIC_URL_ENV];
      const answer = await route('trial/start', { email: 'admin@example.com' });
      expect(answer.status).to.equal(400);
      expect(answer.json.reasonCode).to.equal('no_address');
      expect(calls).to.deep.equal([]);
    });

    it('answers 502 unreachable when the site is down or fails', async () => {
      const down = await route('trial/start', { email: 'admin@example.com' });
      expect(down.status).to.equal(502);
      expect(down.json.reasonCode).to.equal('unreachable');
      process.env[PROCUREMENT_API_URL_ENV] = 'http://127.0.0.1:9/';
      const closed = await route('trial/start', { email: 'admin@example.com' });
      expect(closed.status).to.equal(502);
      expect(closed.json.reasonCode).to.equal('unreachable');
    });
  });

  describe('the usage-metrics config reader', () => {
    const read = (value: string | null, down = false) =>
      metricsConfigReader(
        fakeKv(
          () => value,
          () => down,
        ),
        encryption,
      )();

    it('reads an encrypted value and one kept from before encryption alike', async () => {
      expect(await read(encrypted({ installId: 'a' }))).to.deep.equal({
        installId: 'a',
      });
      expect(await read('{"installId":"a"}')).to.deep.equal({
        installId: 'a',
      });
    });

    it('answers null when nothing is kept or the text is not JSON', async () => {
      expect(await read(null)).to.equal(null);
      expect(await read('')).to.equal(null);
      expect(await read('not json')).to.equal(null);
    });

    it('throws when the store cannot be read, so absent is never assumed', async () => {
      let failed = false;
      try {
        await read(null, true);
      } catch {
        failed = true;
      }
      expect(failed).to.equal(true);
    });
  });

  describe('trial/verify', () => {
    it('installs the trial key the code unlocks, given as JSON text', async () => {
      const key = signed();
      replies['trial/verify'] = {
        status: 200,
        body: {
          licenseKey: JSON.stringify(key),
          expiresAt: 'x',
        },
      };
      const answer = await route('trial/verify', {
        requestId: 'req_1',
        code: '123456',
      });
      expect(answer.status).to.equal(200);
      expect(calls[0]?.body).to.deep.equal({
        requestId: 'req_1',
        code: '123456',
      });
      expect(answer.json).to.include({ installed: true });
      expect(answer.json.status).to.include({ status: 'active' });
      expect(answer.json.status.license).to.include({ type: 'trial' });
      expect(answer.text).to.not.include(key.signature);
    });

    it('installs a key given as the parsed file too', async () => {
      replies['trial/verify'] = {
        status: 200,
        body: { licenseKey: signed(), expiresAt: 'x' },
      };
      const answer = await route('trial/verify', {
        requestId: 'req_1',
        code: '123456',
      });
      expect(answer.json).to.include({ installed: true });
    });

    for (const reason of ['wrong_code', 'expired', 'too_many_tries']) {
      it(`passes on a 400 ${reason}`, async () => {
        replies['trial/verify'] = {
          status: 400,
          body: { reason, message: 'Plain words.' },
        };
        const answer = await route('trial/verify', {
          requestId: 'req_1',
          code: '000000',
        });
        expect(answer.status).to.equal(400);
        expect(answer.json.reasonCode).to.equal(reason);
        expect(await store.read(LICENSE_FILES_KEY)).to.equal(null);
      });
    }

    it('refuses the code, without calling the site, when a key was installed after the code was sent', async () => {
      replies['trial/start'] = {
        status: 200,
        body: { requestId: 'req_1', expiresAt: 'x' },
      };
      expect(
        (await route('trial/start', { email: 'admin@example.com' })).status,
      ).to.equal(200);
      // A purchase (or a paste) lands while the code form is still open.
      const paid = signed({
        licenseId: 'lic_paid',
        type: 'pro',
        seats: 25,
        url: ADDRESS,
      });
      expect(
        (await serve((url) => post(url, { license: paid }))).status,
      ).to.equal(200);
      replies['trial/verify'] = {
        status: 200,
        body: {
          licenseKey: signed({ licenseId: 'lic_trial' }),
          expiresAt: 'x',
        },
      };
      const answer = await route('trial/verify', {
        requestId: 'req_1',
        code: '123456',
      });
      expect(answer.status).to.equal(409);
      expect(answer.json.reasonCode).to.equal('install_licensed');
      expect(calls.map((c) => c.path)).to.deep.equal(['trial/start']);
      const status = (await serve(async (url) =>
        (await fetch(url)).json(),
      )) as {
        license: { licenseId: string; type: string };
      };
      expect(status.license).to.include({ licenseId: 'lic_paid', type: 'pro' });
    });

    it('refuses the trial key, and keeps the paid one in force, when a key was installed while the site answered', async () => {
      const paid = signed({
        licenseId: 'lic_paid',
        type: 'pro',
        seats: 25,
        url: ADDRESS,
      });
      replies['trial/verify'] = async () => {
        // A purchase (or a paste) lands after the code was checked here, before the trial key is issued.
        expect(
          (await serve((url) => post(url, { license: paid }))).status,
        ).to.equal(200);
        return {
          status: 200,
          body: {
            licenseKey: signed({ licenseId: 'lic_trial' }),
            expiresAt: 'x',
          },
        };
      };
      const answer = await route('trial/verify', {
        requestId: 'req_1',
        code: '123456',
      });
      expect(answer.status).to.equal(409);
      expect(answer.json.reasonCode).to.equal('install_licensed');
      const files = (await store.read(LICENSE_FILES_KEY)) as {
        licenses: SignedLicense[];
      };
      expect(files.licenses.map((f) => f.license.licenseId)).to.deep.equal([
        'lic_paid',
      ]);
    });

    it('refuses a code that is not six digits without calling the site', async () => {
      for (const code of ['12345', '1234567', 'abcdef', 123456]) {
        const answer = await route('trial/verify', {
          requestId: 'req_1',
          code,
        });
        expect(answer.status).to.equal(400);
      }
      expect(
        (await route('trial/verify', { requestId: 'a b', code: '123456' }))
          .status,
      ).to.equal(400);
      expect(calls).to.deep.equal([]);
    });

    it('refuses a key that fails verification and stores nothing', async () => {
      replies['trial/verify'] = {
        status: 200,
        body: { licenseKey: signed({}, otherKey), expiresAt: 'x' },
      };
      const answer = await route('trial/verify', {
        requestId: 'req_1',
        code: '123456',
      });
      expect(answer.status).to.equal(400);
      expect(answer.json.code).to.equal('HTTP_LICENSE_BAD_SIGNATURE');
      expect(await store.read(LICENSE_FILES_KEY)).to.equal(null);
    });
  });

  describe('quote', () => {
    const offer = {
      seats: 5,
      chargedSeats: 10,
      unlimited: false,
      listCents: 500000,
      discountCents: 150000,
      totalCents: 350000,
      currency: 'usd',
      launchOffer: true,
    };

    it('sends the seats and address, and the grace end while the upgrade grace runs', async () => {
      replies.quote = { status: 200, body: offer };
      const answer = await route('quote', { seats: 5 });
      expect(answer.json).to.deep.equal(offer);
      expect(calls[0]?.body).to.deep.equal({ seats: 5, installUrl: ADDRESS });
      const upgradedAt = new Date(Date.now() - DAY_MS).toISOString();
      await store.write(UPGRADE_KEY, { upgradedAt, affected: true });
      await route('quote', { seats: 5 });
      expect(calls[1]?.body.graceEndsAt).to.be.a('string');
    });

    for (const [name, change] of [
      ['no currency', { currency: undefined }],
      ['an empty currency', { currency: '' }],
      ['a total that is not a number', { totalCents: '350000' }],
      ['a negative discount', { discountCents: -1 }],
    ] as const) {
      it(`answers 502 unreachable for a price with ${name}`, async () => {
        replies.quote = { status: 200, body: { ...offer, ...change } };
        const answer = await route('quote', { seats: 5 });
        expect(answer.status).to.equal(502);
        expect(answer.json.reasonCode).to.equal('unreachable');
      });
    }

    it('passes on only the fields of the price', async () => {
      replies.quote = {
        status: 200,
        body: { ...offer, launchOfferNote: null, extra: '<b>x</b>' },
      };
      expect((await route('quote', { seats: 5 })).json).to.deep.equal(offer);
    });

    it('refuses seats that are not a positive whole number', async () => {
      for (const seats of [0, -1, 1.5, '10', 100_001]) {
        expect((await route('quote', { seats })).status).to.equal(400);
      }
      expect(calls).to.deep.equal([]);
    });
  });

  describe('checkouts started at the same moment', () => {
    const tokens = (kept: unknown): string[] =>
      (
        (kept as { checkouts?: { claimToken: string }[] } | null)?.checkouts ??
        []
      ).map((item) => item.claimToken);
    const tokenFor = (seats: unknown): string =>
      `claim_token_for_${String(seats)}_users`;

    beforeEach(() => {
      replies.checkout = (body) => ({
        status: 200,
        body: {
          checkoutUrl: 'https://checkout.stripe.com/c/pay/cs_test_1',
          claimToken: tokenFor(body.seats),
        },
      });
    });

    it('keeps both claim tokens when two checkouts are stored together', async () => {
      // Both read the stored list before either writes it.
      store.hold(CHECKOUT_KEY, 2);
      const answers = await Promise.all([
        route('checkout', { email: 'buyer@example.com', seats: 25 }),
        route('checkout', { email: 'buyer@example.com', seats: 30 }),
      ]);
      expect(answers.map((a) => a.status)).to.deep.equal([200, 200]);
      expect(tokens(await store.read(CHECKOUT_KEY)).sort()).to.deep.equal(
        [tokenFor(25), tokenFor(30)].sort(),
      );
    });

    it('keeps a new checkout stored while a claimed one is forgotten', async () => {
      await route('checkout', { email: 'buyer@example.com', seats: 25 });
      // Both read the list; the forget goes last, so a blind write would drop the new token.
      store.hold(CHECKOUT_KEY, 2, true);
      await Promise.all([
        forgetCheckout(store.update, tokenFor(25)),
        beginCheckout(store, async () => null, store.update, {
          email: 'buyer@example.com',
          seats: 30,
        }),
      ]);
      expect(tokens(await store.read(CHECKOUT_KEY))).to.deep.equal([
        tokenFor(30),
      ]);
    });

    it('adds a checkout once when a write commits but reports failure', async () => {
      for (const seats of [11, 12, 13, 14]) {
        await beginCheckout(store, async () => null, store.update, {
          email: 'buyer@example.com',
          seats,
        });
      }
      // The first compare-and-set lands but says it did not, as a store whose reply is lost does.
      let lied = false;
      const lossy = encryptedUpdate(
        {
          get: async <T>(key: string) => (store.data.get(key) ?? null) as T,
          compareAndSet: async <T>(key: string, expected: T | null, next: T) => {
            if ((store.data.get(key) ?? null) !== expected) return false;
            store.data.set(key, next as string);
            if (lied) return true;
            lied = true;
            return false;
          },
        },
        ivEncryption,
      );
      await beginCheckout(store, async () => null, lossy, {
        email: 'buyer@example.com',
        seats: 15,
      });
      expect(tokens(await store.read(CHECKOUT_KEY))).to.deep.equal(
        [15, 14, 13, 12, 11].map(tokenFor),
      );
    });

    it('answers 502 when the stored list keeps moving', async () => {
      const moving = encryptedUpdate(
        {
          get: async <T>() => `iv:${randomUUID()}:{}` as T,
          compareAndSet: async () => false,
        },
        ivEncryption,
      );
      let status = 0;
      try {
        await forgetCheckout(moving, tokenFor(25));
      } catch (error) {
        status = (error as BaseError).statusCode;
      }
      expect(status).to.equal(502);
    });
  });

  describe('checkout and claim', () => {
    const startCheckout = async () => {
      replies.checkout = {
        status: 200,
        body: {
          checkoutUrl: 'https://checkout.stripe.com/c/pay/cs_test_1',
          claimToken: CLAIM_TOKEN,
        },
      };
      return route('checkout', { email: 'buyer@example.com', seats: 25 });
    };

    it('keeps the claim token here and gives the browser only the checkout address', async () => {
      const answer = await startCheckout();
      expect(answer.status).to.equal(200);
      expect(answer.json).to.deep.equal({
        checkoutUrl: 'https://checkout.stripe.com/c/pay/cs_test_1',
      });
      expect(answer.text).to.not.include(CLAIM_TOKEN);
      expect(calls[0]?.body).to.include({
        email: 'buyer@example.com',
        seats: 25,
        installUrl: ADDRESS,
        returnUrl: `${ADDRESS}/workspace/license`,
      });
      expect(calls[0]?.body.installId).to.match(UUID);
      const kept = (await store.read(CHECKOUT_KEY)) as {
        checkouts: { claimToken: string; startedAt: string }[];
      };
      expect(kept.checkouts).to.have.length(1);
      expect(kept.checkouts[0]?.claimToken).to.equal(CLAIM_TOKEN);
      expect(Date.parse(kept.checkouts[0]!.startedAt)).to.be.closeTo(
        Date.now(),
        60_000,
      );
    });

    it('passes on a 409 for a second purchase and a 422 for a loopback address', async () => {
      for (const [status, reason] of [
        [409, 'already_purchased'],
        [422, 'loopback_address'],
      ] as const) {
        replies.checkout = { status, body: { reason, message: 'Words.' } };
        const answer = await route('checkout', {
          email: 'buyer@example.com',
          seats: 25,
        });
        expect(answer.status).to.equal(status);
        expect(answer.json.reasonCode).to.equal(reason);
      }
      expect(await store.read(CHECKOUT_KEY)).to.equal(null);
    });

    for (const checkoutUrl of [
      'https://checkout.stripe.com@evil.example/c/pay/cs_test_1',
      'https://user:pass@checkout.stripe.com/c/pay/cs_test_1',
      'https://evil.example/c/pay/cs_test_1',
      'https://checkout.stripe.com.evil.example/c/pay/cs_test_1',
      'http://checkout.stripe.com/c/pay/cs_test_1',
      'javascript:alert(1)',
    ]) {
      it(`refuses to send the browser to ${checkoutUrl}, and keeps no claim token`, async () => {
        replies.checkout = {
          status: 200,
          body: { checkoutUrl, claimToken: CLAIM_TOKEN },
        };
        const answer = await route('checkout', {
          email: 'buyer@example.com',
          seats: 25,
        });
        expect(answer.status).to.equal(502);
        expect(answer.json.reasonCode).to.equal('unreachable');
        expect(answer.text).to.not.include('evil');
        expect(await store.read(CHECKOUT_KEY)).to.equal(null);
      });
    }

    it('keeps an earlier checkout claimable when another is started', async () => {
      await startCheckout();
      replies.checkout = {
        status: 200,
        body: {
          checkoutUrl: 'https://checkout.stripe.com/c/pay/cs_test_2',
          claimToken: 'second_claim_token',
        },
      };
      await route('checkout', { email: 'buyer@example.com', seats: 30 });
      // The first checkout was the one paid: the site knows only its token for this session.
      replies.claim = (body) =>
        body.claimToken === CLAIM_TOKEN
          ? {
              status: 200,
              body: {
                status: 'issued',
                licenseKey: signed({ type: 'pro', seats: 25, url: ADDRESS }),
              },
            }
          : { status: 404, body: { reason: 'not_found', message: 'No.' } };
      const answer = await route('checkout/claim', { sessionId: 'cs_test_1' });
      expect(answer.json).to.include({ claim: 'issued', installed: true });
      expect(calls.filter((c) => c.path === 'claim')).to.have.length(2);
      // Only the claimed one is forgotten.
      const kept = (await store.read(CHECKOUT_KEY)) as {
        checkouts: { claimToken: string }[];
      };
      expect(kept.checkouts.map((c) => c.claimToken)).to.deep.equal([
        'second_claim_token',
      ]);
    });

    it('answers pending while Stripe has not confirmed payment, and keeps the checkout', async () => {
      await startCheckout();
      replies.claim = { status: 200, body: { status: 'pending' } };
      const answer = await route('checkout/claim', { sessionId: 'cs_test_1' });
      expect(answer.json).to.deep.equal({ claim: 'pending' });
      expect(calls[1]?.body).to.deep.equal({
        sessionId: 'cs_test_1',
        claimToken: CLAIM_TOKEN,
      });
      expect(await store.read(CHECKOUT_KEY)).to.not.equal(null);
    });

    it('installs the issued pro key and forgets the checkout', async () => {
      await startCheckout();
      replies.claim = {
        status: 200,
        body: {
          status: 'issued',
          licenseKey: JSON.stringify(
            signed({ type: 'pro', seats: 25, url: ADDRESS }),
          ),
        },
      };
      const answer = await route('checkout/claim', { sessionId: 'cs_test_1' });
      expect(answer.status).to.equal(200);
      expect(answer.json).to.include({ claim: 'issued', installed: true });
      expect(answer.json.status.license).to.include({ type: 'pro', seats: 25 });
      expect(await store.read(CHECKOUT_KEY)).to.deep.equal({ checkouts: [] });
    });

    it('refuses an issued key that fails verification and keeps nothing installed', async () => {
      await startCheckout();
      replies.claim = {
        status: 200,
        body: {
          status: 'issued',
          licenseKey: signed({ type: 'pro', url: ADDRESS }, otherKey),
        },
      };
      const answer = await route('checkout/claim', { sessionId: 'cs_test_1' });
      expect(answer.status).to.equal(400);
      expect(answer.json.code).to.equal('HTTP_LICENSE_BAD_SIGNATURE');
      expect(await store.read(LICENSE_FILES_KEY)).to.equal(null);
    });

    it('passes on a 404 when the session and token do not match', async () => {
      await startCheckout();
      replies.claim = {
        status: 404,
        body: { reason: 'not_found', message: 'No such purchase.' },
      };
      const answer = await route('checkout/claim', { sessionId: 'cs_other' });
      expect(answer.status).to.equal(404);
      expect(answer.json.reasonCode).to.equal('not_found');
    });

    it('answers no_checkout, without calling the site, when no purchase was started here', async () => {
      const answer = await route('checkout/claim', { sessionId: 'cs_test_1' });
      expect(answer.status).to.equal(404);
      expect(answer.json.reasonCode).to.equal('no_checkout');
      expect(calls).to.deep.equal([]);
    });
  });

  it('refuses anyone who is not an admin, on every route, without calling the site', async () => {
    caller = { userId: 'member', orgId: 'org' };
    for (const [path, body] of [
      ['trial/start', { email: 'admin@example.com' }],
      ['trial/verify', { requestId: 'req_1', code: '123456' }],
      ['quote', { seats: 10 }],
      ['checkout', { email: 'admin@example.com', seats: 10 }],
      ['checkout/claim', { sessionId: 'cs_test_1' }],
    ] as const) {
      expect((await route(path, body)).status, path).to.equal(403);
    }
    expect(calls).to.deep.equal([]);
    expect(store.data.size).to.equal(0);
  });
});
