import { SIGN_IN_CHECK_LIMIT } from '../../../src/modules/auth/utils/signInMethodsThatWork';
/// <reference types="mocha" />
// Serves the real configuration and sign-in settings routers over HTTP, behind the real AuthMiddleware, and lets the
// sign-in route read its settings back through the internal routes as it does in an install. Only the Mongo reads, the
// sign-in policy repository and the key-value store are in memory. No change may leave a workspace whose people could
// sign in only with a code that no mail server can send.
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import express from 'express';
import type { NextFunction, Request, Response } from 'express';
import type { AddressInfo } from 'net';
import type { Server } from 'http';
import http from 'http';
import net from 'net';
import jwt from 'jsonwebtoken';
import { Container } from 'inversify';
import { createConfigurationManagerRouter } from '../../../src/modules/configuration_manager/routes/cm_routes';
import { createOrgAuthConfigRouter } from '../../../src/modules/auth/routes/orgAuthConfig.routes';
import { UserAccountController } from '../../../src/modules/auth/controller/userAccount.controller';
import { ConfigurationManagerService } from '../../../src/modules/auth/services/cm.service';
import { AuthMiddleware } from '../../../src/libs/middlewares/auth.middleware';
import { AuthTokenService } from '../../../src/libs/services/authtoken.service';
import { OAuthTokenService } from '../../../src/modules/oauth_provider/services/oauth_token.service';
import { ErrorMiddleware } from '../../../src/libs/middlewares/error.middleware';
import { EncryptionService } from '../../../src/libs/encryptor/encryptor';
import { loadConfigurationManagerConfig } from '../../../src/modules/configuration_manager/config/config';
import { configPaths } from '../../../src/modules/configuration_manager/paths/paths';
import { Users } from '../../../src/modules/user_management/schema/users.schema';
import { Org } from '../../../src/modules/user_management/schema/org.schema';
import { UserActivities } from '../../../src/modules/auth/schema/userActivities.schema';
import * as userAdminService from '../../../src/modules/user_management/services/user-admin.service';
import {
  getOrgAuthConfigRepository, setOrgAuthConfigRepository,
  type OrgAuthConfigRepository,
} from '../../../src/libs/repositories/org-auth-config';
import type { Logger } from '../../../src/libs/services/logger.service';
import { oneSignInChangeAtATime } from '../../../src/modules/auth/utils/signInChanges';
import { BaseError } from '../../../src/libs/errors/base.error';
import { useCommunitySignInLists, useSignInLists } from '../../helpers/sign-in-lists';
import { getUserRepository } from '../../../src/libs/repositories/user';
import { getCredentialRepository } from '../../../src/libs/repositories/credential';
import { getOrgRepository } from '../../../src/libs/repositories/org';

const JWT_SECRET = 'lockout-jwt-secret-0123456789abcdef';
const SCOPED_SECRET = 'lockout-scoped-secret-0123456789abcd';
const ADMIN = '64b000000000000000000001';
const ORG = '64b0000000000000000000a1';

const chain = (result: unknown) => {
  const c: Record<string, unknown> = {};
  c.select = () => c;
  c.sort = () => c;
  c.lean = () => c;
  c.exec = async () => result;
  c.then = (ok: (v: unknown) => unknown, ko: (e: unknown) => unknown) => Promise.resolve(result).then(ok, ko);
  return c;
};

const session = () => {
  const iat = Math.floor(Date.now() / 1000) - 3600;
  return jwt.sign(
    { userId: ADMIN, orgId: ORG, email: 'admin@example.invalid', role: 'admin', iat, tokenClass: 'session', sst: iat * 1000 },
    JWT_SECRET,
    { expiresIn: '3h' },
  );
};

async function startSinks() {
  const smtp = net.createServer((socket) => {
    socket.write('220 sink ESMTP\r\n');
    socket.on('data', (chunk) => {
      const line = chunk.toString().toUpperCase();
      if (line.startsWith('EHLO')) socket.write('250-sink\r\n250 OK\r\n');
      else if (line.startsWith('QUIT')) socket.end('221 bye\r\n');
      else socket.write('250 OK\r\n');
    });
    socket.on('error', () => undefined);
  });
  let reloadDelayMs = 0;
  let reloadStatus = 200;
  const mail = http.createServer((_req, res) => {
    const answer = () => { res.statusCode = reloadStatus; res.end(reloadStatus === 200 ? '{}' : '{"message":"upstream detail"}'); };
    if (reloadDelayMs === 0) answer();
    else if (reloadDelayMs > 0) setTimeout(answer, reloadDelayMs).unref();
  });
  await Promise.all([
    new Promise<void>((r) => smtp.listen(0, '127.0.0.1', () => r())),
    new Promise<void>((r) => mail.listen(0, '127.0.0.1', () => r())),
  ]);
  return {
    smtpPort: (smtp.address() as AddressInfo).port,
    mailUrl: `http://127.0.0.1:${(mail.address() as AddressInfo).port}`,
    /** How long the mail service takes to answer a reload: 0 at once, below 0 never. */
    reloadTakes: (ms: number) => { reloadDelayMs = ms; },
    reloadAnswers: (status: number) => { reloadStatus = status; },
    close: () => {
      mail.closeAllConnections();
      return Promise.all([new Promise((r) => smtp.close(r)), new Promise((r) => mail.close(r))]);
    },
  };
}

const seal = (value: object): string => {
  const cfg = loadConfigurationManagerConfig();
  return EncryptionService.getInstance(cfg.algorithm, cfg.secretKey).encrypt(JSON.stringify(value));
};

import { getSignInGate, setSignInGate } from '../../../src/libs/edition/sign-in-gate';
import { withoutRemovedSignInMethods } from '../../../src/modules/auth/utils/removedSignInMethods';

describe('No change leaves a workspace without a way to sign in because mail does not work', function () {
  this.timeout(30000);
  useCommunitySignInLists();

  let sinks: Awaited<ReturnType<typeof startSinks>>;
  let server: Server;
  let baseUrl: string;
  let store: Map<string, string>;
  let writes: string[];
  let policy: string[][] | null;
  let policyWrites: number;
  /** Whether the workspace's one administrator has a password. */
  let adminPassword: boolean;
  let accounts: UserAccountController;
  let savedSecretKey: string | undefined;
  /** Holds each store write open, so that two requests are in flight at once. */
  let writeDelayMs: number;
  let adminCheck: () => Promise<{ statusCode: number }>;
  /** Awaited before every read of the settings store. */
  let beforeRead: () => Promise<void>;

  const pause = () => new Promise((r) => setTimeout(r, writeDelayMs));

  before(async () => { sinks = await startSinks(); });
  after(async () => { await sinks.close(); });

  const mailSettings = (extra: object = {}) =>
    seal({ host: '127.0.0.1', port: sinks.smtpPort, fromEmail: 'noreply@example.invalid', ...extra });
  const mailIs = (state: 'present' | 'off' | 'missing') => {
    if (state === 'missing') store.delete(configPaths.smtp);
    else store.set(configPaths.smtp, mailSettings(state === 'off' ? { enabled: false } : {}));
  };
  const stepsOf = (methods: string[][]) =>
    methods.map((types, i) => ({ order: i + 1, allowedMethods: types.map((type) => ({ type })) }));

  beforeEach(async () => {
    savedSecretKey = process.env.SECRET_KEY;
    process.env.SECRET_KEY = process.env.SECRET_KEY || 'bebe4bcfae5282d8e801761bb8acf01feb1080daa1d12f0fb516bb12861487e6';
    store = new Map();
    writes = [];
    policy = [['password']];
    policyWrites = 0;
    adminCheck = async () => ({ statusCode: 200 });
    writeDelayMs = 0;
    beforeRead = async () => undefined;
    adminPassword = true;
    sinon.stub(getUserRepository(), 'listAdminIds').resolves([ADMIN]);
    sinon.stub(getUserRepository(), 'listLiveByIds').resolves([{ _id: ADMIN, orgId: ORG, email: 'admin@example.invalid' }] as never);
    sinon.stub(getCredentialRepository(), 'find').callsFake(async () => (adminPassword ? ({ hashedPassword: 'h' } as never) : null));
    sinon.stub(getCredentialRepository(), 'userIdsWithPassword').callsFake(async (_org: string, ids: string[]) => (adminPassword ? ids : []));

    const kv = {
      get: async (k: string) => { await beforeRead(); return store.get(k) ?? null; },
      set: async (k: string, v: string) => { await pause(); writes.push(k); store.set(k, v); },
      delete: async (k: string) => { await pause(); writes.push(`delete ${k}`); store.delete(k); },
      compareAndSet: async (k: string, expected: string | null, v: string) => {
        await pause();
        if ((store.get(k) ?? null) !== expected) return false;
        writes.push(k);
        store.set(k, v);
        return true;
      },
    };
    const dto = () => (policy === null ? null : { orgId: ORG, authSteps: stepsOf(policy) });
    setOrgAuthConfigRepository({
      get: async () => dto(),
      replaceSteps: async (_org: string, steps: Array<{ allowedMethods: Array<{ type: string }> }>) => {
        await pause();
        policy = steps.map((s) => s.allowedMethods.map((m) => m.type));
        policyWrites += 1;
        return dto();
      },
    } as unknown as OrgAuthConfigRepository);

    sinon.stub(Users, 'findOne').callsFake((() => chain({
      _id: ADMIN, orgId: ORG, email: 'admin@example.invalid', fullName: 'Test Admin',
      role: 'admin', kind: 'user', isDeleted: false, isDisabled: false,
    })) as never);
    sinon.stub(Org, 'findOne').callsFake((() => chain({ _id: ORG, accountType: 'business' })) as never);
    sinon.stub(UserActivities, 'findOne').callsFake((() => chain(null)) as never);
    sinon.stub(userAdminService, 'isUserOrgAdmin').resolves(true);

    const logger = { debug: sinon.stub(), info: sinon.stub(), warn: sinon.stub(), error: sinon.stub() } as unknown as Logger;
    const oauth = new OAuthTokenService(logger, { algorithm: 'HS256', secret: JWT_SECRET }, 'https://lockout.invalid');
    const events = { start: sinon.stub(), publishEvent: sinon.stub(), stop: sinon.stub() };
    const appConfig = {
      aiBackend: 'http://127.0.0.1:1', cmBackend: '', communicationBackend: sinks.mailUrl, scopedJwtSecret: SCOPED_SECRET,
    };
    const authMiddleware = new AuthMiddleware(logger, new AuthTokenService(JWT_SECRET, SCOPED_SECRET), () => oauth);
    accounts = Object.create(UserAccountController.prototype) as UserAccountController;
    Object.assign(accounts, {
      config: appConfig,
      configurationManagerService: new ConfigurationManagerService(),
      iamService: { checkAdminUser: () => adminCheck() },
      logger,
    });
    const container = new Container();
    container.bind('KeyValueStoreService').toConstantValue(kv);
    container.bind('AppConfig').toConstantValue(appConfig);
    container.bind('EntitiesEventProducer').toConstantValue(events);
    container.bind('AiConfigEventProducer').toConstantValue(events);
    container.bind('SyncEventProducer').toConstantValue(events);
    container.bind('ConfigService').toConstantValue({ updateConfig: async () => ({ statusCode: 200, data: {} }) });
    container.bind('AuthMiddleware').toConstantValue(authMiddleware);
    container.bind('UserAccountController').toConstantValue(accounts);

    const app = express();
    app.use(express.json());
    app.use('/api/v1/configurationManager', createConfigurationManagerRouter(container));
    app.use('/orgAuthConfig', createOrgAuthConfigRouter(container));
    app.use((err: unknown, req: Request, res: Response, next: NextFunction) => ErrorMiddleware.handleError()(err as Error, req, res, next));
    server = await new Promise<Server>((resolve) => { const s = app.listen(0, '127.0.0.1', () => resolve(s)); });
    baseUrl = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
    appConfig.cmBackend = baseUrl;
  });

  afterEach(async () => {
    sinks.reloadTakes(0);
    sinks.reloadAnswers(200);
    sinon.restore();
    setOrgAuthConfigRepository();
    if (savedSecretKey === undefined) delete process.env.SECRET_KEY; else process.env.SECRET_KEY = savedSecretKey;
    server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
  });

  const call = async (method: string, path: string, body?: unknown) => {
    const res = await fetch(`${baseUrl}${path}`, {
      method,
      headers: { 'content-type': 'application/json', authorization: `Bearer ${session()}` },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    return { status: res.status, text: await res.text() };
  };
  const deleteMail = () => call('DELETE', '/api/v1/configurationManager/smtpConfig');
  const switchMail = (enabled: boolean) => call('PUT', '/api/v1/configurationManager/smtpConfig/enabled', { enabled });
  const saveMail = () => call('POST', '/api/v1/configurationManager/smtpConfig', {
    host: '127.0.0.1', port: sinks.smtpPort, fromEmail: 'noreply@example.invalid',
  });
  const savePolicy = (methods: string[][]) => call('POST', '/orgAuthConfig/updateAuthMethod', { authMethod: stepsOf(methods) });

  const REMOVALS = [
    { name: 'deleting the mail settings', run: deleteMail },
    { name: 'turning mail off', run: () => switchMail(false) },
  ];

  describe('making emailed codes the only sign-in', () => {
    for (const [mail, status] of [['missing', 400], ['off', 400], ['present', 200]] as const) {
      it(`is answered ${status} while mail is ${mail}`, async () => {
        mailIs(mail);
        const r = await savePolicy([['otp']]);
        expect(r.status, r.text).to.equal(status);
        expect(policyWrites).to.equal(status === 200 ? 1 : 0);
      });
    }
  });

  for (const removal of REMOVALS) {
    describe(removal.name, () => {
      beforeEach(() => mailIs('present'));

      const REFUSED: Array<[string, string[][]]> = [
        ['emailed codes are the only method', [['otp']]],
        ['a second step is only emailed codes', [['password'], ['otp']]],
        ['the other method listed is a Google sign-in with no client ID', [['otp', 'google']]],
        ['the other method listed is a Microsoft sign-in with no client ID', [['otp', 'microsoft']]],
        ['the other method listed is one this install no longer offers', [['otp', 'github']]],
      ];
      for (const [why, methods] of REFUSED) {
        it(`is refused when ${why}, and nothing is stored`, async () => {
          policy = methods;
          const before = store.get(configPaths.smtp);
          const r = await removal.run();
          expect(r.status, r.text).to.equal(400);
          expect(r.text).to.contain('sign_in_needs_mail');
          expect(r.text).to.contain('First add another sign-in method');
          expect(store.get(configPaths.smtp)).to.equal(before);
          expect(writes, 'a store write is what writes the audit line').to.deep.equal([]);
        });
      }

      const ACCEPTED: Array<[string, string[][], () => void]> = [
        ['password is also allowed', [['otp', 'password']], () => undefined],
        ['a configured Google sign-in is also allowed', [['otp', 'google']], () => {
          store.set(configPaths.auth.google, seal({ clientId: 'cid' }));
        }],
        ['emailed codes are not used at all', [['password']], () => undefined],
      ];
      for (const [why, methods, arrange] of ACCEPTED) {
        it(`is accepted when ${why}`, async () => {
          policy = methods;
          arrange();
          const r = await removal.run();
          expect(r.status, r.text).to.equal(200);
          expect(writes.length).to.be.greaterThan(0);
        });
      }
    });
  }

  it('refuses, rather than guesses, when the other method\'s settings cannot be read', async () => {
    mailIs('present');
    policy = [['otp', 'google']];
    store.set(configPaths.auth.google, 'not-ciphertext');
    const r = await deleteMail();
    expect(r.status, r.text).to.equal(503);
    expect(writes).to.deep.equal([]);
  });

  describe('two changes at the same moment', () => {
    for (const removal of REMOVALS) {
      it(`${removal.name} and making codes the only method: one of them is refused`, async () => {
        for (let round = 0; round < 5; round += 1) {
          policy = [['password', 'otp']];
          mailIs('present');
          writeDelayMs = 25;
          const [mail, signIn] = await Promise.all([removal.run(), savePolicy([['otp']])]);
          writeDelayMs = 0;
          expect([mail.status, signIn.status].sort(), `${mail.text} ${signIn.text}`).to.deep.equal([200, 400]);
          const mailWorks = signIn.status === 200;
          expect(mail.status === 400, 'the change that was kept matches what was stored').to.equal(mailWorks);
        }
      });
    }
  });

  describe('an install already in the bad state', () => {
    for (const mail of ['missing', 'off'] as const) {
      describe(`codes only, mail ${mail}`, () => {
        beforeEach(() => { policy = [['otp']]; mailIs(mail); });

        it('can be given mail settings', async () => {
          const r = await saveMail();
          expect(r.status, r.text).to.equal(200);
        });

        it('can be given another sign-in method', async () => {
          const r = await savePolicy([['otp', 'password']]);
          expect(r.status, r.text).to.equal(200);
        });

        it('can still delete the mail settings, which loses nothing', async () => {
          const r = await deleteMail();
          expect(r.status, r.text).to.equal(200);
        });
      });
    }

    it('can turn mail back on', async () => {
      policy = [['otp']];
      mailIs('off');
      const r = await switchMail(true);
      expect(r.status, r.text).to.equal(200);
    });
  });

  it('before first setup, with no sign-in policy yet, mail can be saved, switched off and deleted', async () => {
    policy = null;
    for (const run of [saveMail, () => switchMail(false), deleteMail]) {
      const r = await run();
      expect(r.status, r.text).to.equal(200);
    }
  });

  const smtpConfig = '/api/v1/configurationManager/smtpConfig';
  const storedMail = () => {
    const raw = store.get(configPaths.smtp);
    const cfg = loadConfigurationManagerConfig();
    return raw ? (JSON.parse(EncryptionService.getInstance(cfg.algorithm, cfg.secretKey).decrypt(raw)) as { enabled?: unknown }) : null;
  };

  describe('what a request body says does not decide what its route does', () => {
    beforeEach(() => { policy = [['otp']]; mailIs('present'); });

    const BODIES: unknown[] = [{ enabled: true }, { enabled: true, anything: 1 }, { enabled: false }, { enabled: 'true' }, {}, []];
    for (const body of BODIES) {
      it(`deleting with the body ${JSON.stringify(body)} is refused, and nothing is stored`, async () => {
        const r = await call('DELETE', smtpConfig, body);
        expect(r.status, r.text).to.equal(400);
        expect(r.text).to.contain('sign_in_needs_mail');
        expect(writes).to.deep.equal([]);
      });
    }

    for (const body of [{ enabled: 'false' }, { enabled: 'true' }, { enabled: 0 }, { enabled: null }, {}, []]) {
      it(`PUT enabled with the body ${JSON.stringify(body)} stores nothing`, async () => {
        const r = await call('PUT', `${smtpConfig}/enabled`, body);
        expect(r.status, r.text).to.equal(400);
        expect(writes).to.deep.equal([]);
      });
    }

    it('PUT enabled:false with another field is still turning mail off, so refused', async () => {
      const r = await call('PUT', `${smtpConfig}/enabled`, { enabled: false, anything: true });
      expect(r.status, r.text).to.equal(400);
      expect(r.text).to.contain('sign_in_needs_mail');
    });

    it('turning mail on while it is on is accepted', async () => {
      const r = await switchMail(true);
      expect(r.status, r.text).to.equal(200);
    });

    it('saving the mail settings with enabled:false in the body does not turn mail off', async () => {
      await call('POST', smtpConfig, { host: '127.0.0.1', port: sinks.smtpPort, fromEmail: 'noreply@example.invalid', enabled: false });
      expect(storedMail()?.enabled).to.not.equal(false);
    });

    it('replacing the mail settings works', async () => {
      const r = await saveMail();
      expect(r.status, r.text).to.equal(200);
    });
  });

  describe('a method known to work settles it, whatever the order', () => {
    const unreadable = (path: string) => store.set(path, 'not-ciphertext');
    beforeEach(() => mailIs('present'));

    for (const order of [['otp', 'google', 'microsoft'], ['otp', 'microsoft', 'google'], ['google', 'microsoft', 'otp']]) {
      it(`mail can be turned off when Microsoft works and Google cannot be read (${order.join()})`, async () => {
        policy = [order];
        unreadable(configPaths.auth.google);
        store.set(configPaths.auth.microsoft, seal({ clientId: 'c' }));
        const r = await switchMail(false);
        expect(r.status, r.text).to.equal(200);
      });
    }

    for (const order of [['otp', 'google'], ['google', 'otp']]) {
      it(`codes settle a save when Google cannot be read (${order.join()})`, async () => {
        policy = [['password']];
        unreadable(configPaths.auth.google);
        const r = await savePolicy([order]);
        expect(r.status, r.text).to.equal(200);
      });

      it(`Google settles a save when the mail settings cannot be read (${order.join()})`, async () => {
        policy = [order];
        unreadable(configPaths.smtp);
        store.set(configPaths.auth.google, seal({ clientId: 'c' }));
        const r = await savePolicy([order]);
        expect(r.status, r.text).to.equal(200);
      });
    }

    it('names the method whose settings cannot be read, when nothing else works', async () => {
      policy = [['otp', 'google']];
      unreadable(configPaths.auth.google);
      const r = await switchMail(false);
      expect(r.status, r.text).to.equal(503);
      expect(r.text).to.contain('Google');
      expect(writes).to.deep.equal([]);
    });

    it('a step that certainly has no way in is judged so, whatever another step cannot read', async () => {
      policy = [['google'], ['otp', 'microsoft']];
      unreadable(configPaths.auth.google);
      unreadable(configPaths.auth.microsoft);
      mailIs('off');
      const r = await savePolicy([['google'], ['otp']]);
      expect(r.status, r.text).to.equal(400);
    });
  });

  describe('accepted changes that take nothing away', () => {
    beforeEach(() => mailIs('present'));

    it('a three-step policy whose mail step also has a configured provider lets mail go', async () => {
      policy = [['password'], ['otp', 'google'], ['microsoft']];
      store.set(configPaths.auth.google, seal({ clientId: 'c' }));
      store.set(configPaths.auth.microsoft, seal({ clientId: 'c' }));
      const r = await deleteMail();
      expect(r.status, r.text).to.equal(200);
    });

    it('a policy that cannot be passed for another reason does not hold mail', async () => {
      policy = [['google'], ['otp']];
      const r = await switchMail(false);
      expect(r.status, r.text).to.equal(200);
    });

    it('mail settings saved by half, which send nothing, can be deleted', async () => {
      policy = [['otp']];
      store.set(configPaths.smtp, seal({ host: 'h', port: 25 }));
      const r = await deleteMail();
      expect(r.status, r.text).to.equal(200);
    });
  });

  describe('a mail service that is slow to reload', () => {
    beforeEach(() => { policy = [['password', 'otp']]; mailIs('present'); });

    for (const [name, change] of [
      ['turning mail on', () => switchMail(true)],
      ['turning mail off', () => switchMail(false)],
      ['deleting the mail settings', deleteMail],
    ] as const) {
      it(`${name}: a sign-in save does not wait for the reload`, async () => {
        sinks.reloadTakes(3000);
        const slow = change();
        await new Promise((r) => setTimeout(r, 200));
        const started = Date.now();
        const r = await savePolicy([['password']]);
        expect(r.status, r.text).to.equal(200);
        expect(Date.now() - started).to.be.lessThan(1500);
        expect((await slow).status).to.equal(200);
      });
    }

    for (const status of [500, 401]) {
      it(`says the change is saved when the mail service answers the reload with ${String(status)}`, async () => {
        sinks.reloadAnswers(status);
        const r = await switchMail(false);
        expect(r.status, r.text).to.equal(503);
        const { message } = JSON.parse(r.text).error as { message: string };
        expect(message).to.match(/^The change is saved, but the mail service .*Check the current settings before changing them again\.$/);
        expect(r.text).to.not.contain('upstream detail');
        expect(storedMail()?.enabled).to.equal(false);
      });
    }

    it('gives up on a reload that never answers, after the change is stored', async () => {
      sinks.reloadTakes(-1);
      const started = Date.now();
      const r = await switchMail(false);
      expect(r.status, r.text).to.equal(504);
      // Not "try again": the change is stored, and the answer says so.
      const { message } = JSON.parse(r.text).error as { message: string };
      expect(message).to.match(/^The change is saved, but the mail service /);
      // A resend could replace what someone else has saved since, so the answer never asks for one.
      expect(message).to.not.match(/send the same change again to/i);
      expect(message).to.match(/Check the current settings before changing them again\.$/);
      expect(Date.now() - started).to.be.within(9000, 15000);
      expect(storedMail()?.enabled).to.equal(false);
    });
  });

  describe('a change that cannot get its turn', () => {
    it('is told to try again after ten seconds, and the next one still runs', async () => {
      const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
      let finish!: () => void;
      const stuck = oneSignInChangeAtATime(() => new Promise<void>((r) => { finish = r; }));
      const waiting = oneSignInChangeAtATime(async () => 'ran').then(() => null, (e: unknown) => e as Error & { statusCode?: number });
      await clock.tickAsync(10_001);
      const refusal = await waiting;
      expect(refusal?.statusCode).to.equal(503);
      expect(refusal?.message).to.contain('Try again');
      finish();
      await stuck;
      clock.restore();
      expect(await oneSignInChangeAtATime(async () => 'ran')).to.equal('ran');
    });
  });

  describe('callers told to try again', () => {
    /** Runs changes under a fake clock; `running` counts how many are inside at once. */
    const lock = () => {
      let inside = 0;
      const seen = { most: 0, ran: [] as number[] };
      const change = (n: number, ms: number) =>
        oneSignInChangeAtATime(async () => {
          inside += 1;
          seen.most = Math.max(seen.most, inside);
          await new Promise((r) => setTimeout(r, ms));
          inside -= 1;
          seen.ran.push(n);
        }).then(() => 'ok', () => 'busy');
      return { seen, change };
    };

    it('their change is never made later, and the ones after it keep their order', async () => {
      const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
      const { seen, change } = lock();
      const first = [change(0, 10_300), change(1, 10), change(2, 10)];
      await clock.tickAsync(5_000);
      const later = [change(3, 200), change(4, 200)];
      await clock.tickAsync(20_000);
      clock.restore();
      expect(await Promise.all([...first, ...later])).to.deep.equal(['ok', 'busy', 'busy', 'ok', 'ok']);
      expect(seen).to.deep.equal({ most: 1, ran: [0, 3, 4] });
    });

    it('one that arrives after a waiter gave up still waits for the change that runs', async () => {
      const clock = sinon.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
      const { seen, change } = lock();
      const first = change(0, 14_000);
      const gaveUp = change(1, 10);
      await clock.tickAsync(10_001);
      const late = change(2, 10);
      await clock.tickAsync(20_000);
      clock.restore();
      expect(await Promise.all([first, gaveUp, late])).to.deep.equal(['ok', 'busy', 'ok']);
      expect(seen).to.deep.equal({ most: 1, ran: [0, 2] });
    });
  });

  describe('a setting that is never answered', () => {
    it('ends the save with a 503, stores nothing and lets the next change through', async () => {
      mailIs('present');
      const get = store.get.bind(store);
      store.get = (k: string) => (k === configPaths.auth.google
        ? (new Promise<string>(() => undefined) as unknown as string)
        : get(k));
      const started = Date.now();
      const r = await savePolicy([['google']]);
      expect(r.status, r.text).to.equal(503);
      expect(JSON.parse(r.text).error.reasonCode).to.equal('sign_in_check_failed');
      expect(Date.now() - started).to.be.within(9000, 15000);
      expect(policyWrites).to.equal(0);
      expect((await savePolicy([['password']])).status).to.equal(200);
    });
  });

  it('mail is saved while a policy save still waits to hear whether the caller is an admin', async () => {
    mailIs('present');
    let answer!: (value: { statusCode: number }) => void;
    const asked = new Promise<void>((resolve) => {
      adminCheck = () => { resolve(); return new Promise((r) => { answer = r; }); };
    });
    const saving = savePolicy([['otp']]);
    await asked;
    const mail = await Promise.race([deleteMail(), new Promise<null>((r) => setTimeout(r, 3000, null))]);
    answer({ statusCode: 200 });
    // Judged on the settings as they are once its turn comes, not as they were when it was sent.
    expect((await saving).status).to.equal(400);
    expect(mail?.status).to.equal(200);
    expect(policyWrites).to.equal(0);
  });

  describe('a store that goes silent while a change holds its turn', () => {
    const limit = SIGN_IN_CHECK_LIMIT.ms;
    beforeEach(() => { SIGN_IN_CHECK_LIMIT.ms = 200; });
    afterEach(() => { SIGN_IN_CHECK_LIMIT.ms = limit; });

    const CHANGES: Array<[string, () => Promise<{ status: number; text: string }>]> = [
      ['the mail settings deleted', deleteMail],
      ['mail turned off', () => switchMail(false)],
      ['mail turned on', () => switchMail(true)],
      ['the mail settings saved', saveMail],
      ['the sign-in methods saved', () => savePolicy([['password']])],
    ];
    const within = <T>(ms: number, p: Promise<T>): Promise<T | null> =>
      Promise.race([p, new Promise<null>((resolve) => setTimeout(resolve, ms, null))]);

    for (const [name, change] of CHANGES) {
      it(`${name}: whichever read it is silent from, the turn is over within one limit`, async function () {
        this.timeout(90000);
        let count = 0;
        let silentFrom = 0;
        let hung: boolean;
        const gate = async (): Promise<void> => {
          count += 1;
          if (silentFrom > 0 && count >= silentFrom && writes.length === 0 && policyWrites === 0) {
            hung = true;
            await new Promise<never>(() => undefined);
          }
        };
        beforeRead = gate;
        const stored = getOrgAuthConfigRepository();
        const read = stored.get.bind(stored);
        stored.get = (async (org: string) => { await gate(); return read(org); }) as never;

        let from = 1;
        for (; from < 40; from += 1) {
          store.clear();
          mailIs('present');
          policy = [['password']];
          policyWrites = 0;
          writes = [];
          count = 0;
          hung = false;
          silentFrom = from;
          const answer = await within(1500, change());
          silentFrom = 0;
          if (!hung) break;
          // A read made before the turn holds only its own request; one made inside it is answered at the limit.
          if (answer !== null) expect(answer.status, `read ${String(from)}: ${answer.text}`).to.equal(503);
          expect(writes, `read ${String(from)}`).to.deep.equal([]);
          const next = await within(1500, savePolicy([['password']]));
          expect(next?.status, `the change after silence from read ${String(from)}`).to.equal(200);
        }
        expect(from, 'every read was reached').to.be.within(2, 39);
      });
    }
  });

  describe('a sign-in policy that cannot be read', () => {
    const failures: Array<[string, () => Error]> = [
      ['the database drops the connection', () => new Error('Connection terminated at db.internal:5432')],
      ['the repository raises an infrastructure error', () => new (class extends BaseError {})('MONGO_ERROR', 'no primary at db.internal:27017', 500)],
    ];
    for (const [why, failure] of failures) {
      for (const removal of REMOVALS) {
        it(`${removal.name} is a retryable 503 with nothing changed when ${why}`, async () => {
          mailIs('present');
          setOrgAuthConfigRepository({
            get: async () => { throw failure(); },
          } as unknown as OrgAuthConfigRepository);
          const r = await removal.run();
          expect(r.status, r.text).to.equal(503);
          expect(r.text).to.not.contain('db.internal');
          expect(JSON.parse(r.text).error.reasonCode).to.equal('sign_in_check_failed');
          expect(writes).to.deep.equal([]);
        });
      }
    }
  });

  it('saving the mail settings waits for a change that is being saved, then stores them', async () => {
    policy = [['password']];
    let finish!: () => void;
    const running = oneSignInChangeAtATime(() => new Promise<void>((r) => { finish = r; }));
    const saving = saveMail();
    try {
      await new Promise((r) => setTimeout(r, 1500));
      expect(writes).to.deep.equal([]);
    } finally {
      finish();
      await running;
    }
    const r = await saving;
    expect(r.status, r.text).to.equal(200);
    expect(writes).to.deep.equal([configPaths.smtp]);
  });

  describe('Microsoft settings still stored where the Azure AD method kept them', () => {
    beforeEach(() => { policy = [['otp', 'microsoft']]; mailIs('present'); });

    for (const removal of REMOVALS) {
      it(`${removal.name} is accepted, because Microsoft sign-in runs on them`, async () => {
        store.set(configPaths.auth.azureAD, seal({ clientId: 'cid', tenantId: 't' }));
        const r = await removal.run();
        expect(r.status, r.text).to.equal(200);
      });

      it(`${removal.name} is refused when they name no client`, async () => {
        store.set(configPaths.auth.azureAD, seal({ tenantId: 't' }));
        const r = await removal.run();
        expect(r.status, r.text).to.equal(400);
        expect(writes).to.deep.equal([]);
      });
    }
  });

  it('a settings store that raises its own error is a retryable 503 that keeps its address to itself', async () => {
    policy = [['otp', 'google']];
    mailIs('present');
    const get = store.get.bind(store);
    store.get = (k: string) => {
      if (k === configPaths.auth.google || k.endsWith(configPaths.auth.google)) {
        throw Object.assign(new Error('connect ECONNREFUSED 127.0.0.1:6379'), { code: 'ECONNREFUSED' });
      }
      return get(k);
    };
    const r = await switchMail(false);
    expect(r.status, r.text).to.equal(503);
    expect(r.text).to.not.contain('6379');
    expect(JSON.parse(r.text).error.reasonCode).to.equal('sign_in_check_failed');
    expect(writes).to.deep.equal([]);
  });

  it('a refused change does not hold up the next one', async () => {
    policy = [['otp']]; mailIs('present');
    expect((await deleteMail()).status).to.equal(400);
    expect((await savePolicy([['otp', 'password']])).status).to.equal(200);
    expect((await deleteMail()).status).to.equal(200);
  });

  it('twenty mixed changes at once leave a way to sign in', async () => {
    policy = [['password', 'otp']]; mailIs('present'); writeDelayMs = 5;
    const changes = [deleteMail, () => savePolicy([['otp']]), saveMail, () => switchMail(false), () => savePolicy([['otp', 'password']])];
    const order = Array.from({ length: 20 }, (_, i) => i % changes.length).sort(() => Math.random() - 0.5);
    const all = await Promise.all(order.map((i) => changes[i]!()));
    expect(all.every((r) => [200, 400, 404, 409].includes(r.status)), all.map((r) => r.status).join()).to.equal(true);
    const mail = storedMail();
    const works = policy!.every((step) => step.includes('password') || (step.includes('otp') && mail !== null && mail.enabled !== false));
    expect(works, `${order.join()} ${JSON.stringify({ policy, mail: mail && { enabled: mail.enabled } })}`).to.equal(true);
  });

  const raw = async (method: string, path: string, headers: Record<string, string>, body?: string) =>
    new Promise<{ status: number; text: string }>((resolve, reject) => {
      const u = new URL(`${baseUrl}${path}`);
      const r = http.request({ host: u.hostname, port: u.port, path, method, headers: { authorization: `Bearer ${session()}`, ...headers, ...(body !== undefined && { 'content-length': String(Buffer.byteLength(body)) }) } },
        (res) => { let t = ''; res.on('data', (c) => { t += String(c); }); res.on('end', () => resolve({ status: res.statusCode ?? 0, text: t })); });
      r.on('error', reject); r.end(body);
    });
  const mailSendsNow = () => { const m = store.get(configPaths.smtp); if (!m) return false; const cfg = loadConfigurationManagerConfig(); return (JSON.parse(EncryptionService.getInstance(cfg.algorithm, cfg.secretKey).decrypt(m)) as { enabled?: boolean }).enabled !== false; };

  describe('no request form stops mail while codes are the only way in', () => {
    const BODIES: Array<[string, string]> = [
      ['application/json', '{"enabled":true}'], ['application/json', '{"enabled":true,"enabled":false}'], ['application/json', '{"enabled":false,"enabled":true}'],
      ['application/json', '[]'], ['application/json', '[{"enabled":true}]'], ['application/json', '{"body":{"enabled":true}}'], ['application/json', '{"__proto__":{"enabled":true}}'],
      ['application/json', '{"constructor":{"prototype":{"enabled":true}}}'], ['application/json', '{"enabled":[false]}'], ['application/json', '{"enabled":{"valueOf":false}}'], ['application/json', '{"enabled":""}'], ['application/json', '{"enabled":0}'],
      ['application/json; charset=utf-16le', '{"enabled":true}'], ['application/x-www-form-urlencoded', 'enabled=true'], ['text/plain', '{"enabled":true}'], ['application/json', ''], ['application/merge-patch+json', '{"enabled":true}'],
    ];
    const FORMS: Array<[string, string, Record<string, string>]> = [
      ['DELETE', '', {}], ['DELETE', '/', {}], ['DELETE', '?enabled=true', {}], ['DELETE', '/enabled', {}], ['PUT', '/enabled', {}], ['PUT', '/enabled/', {}], ['PUT', '/enabled?enabled=true', {}], ['PATCH', '/enabled', {}], ['PATCH', '', {}], ['PUT', '', {}],
      ['POST', '', { 'x-http-method-override': 'DELETE' }], ['POST', '?_method=DELETE', { 'x-method-override': 'DELETE', 'x-http-method': 'DELETE' }], ['POST', '/enabled', { 'x-http-method-override': 'PUT' }], ['GET', '', { 'x-http-method-override': 'DELETE' }],
      ['DELETE', '', { 'x-http-method-override': 'PUT' }],
    ];
    it(`${String(BODIES.length)} bodies on ${String(FORMS.length)} forms, in two spellings of the path`, async function () {
      this.timeout(120_000);
      policy = [['otp']];
      const leaks: string[] = [];
      for (const base of ['/api/v1/configurationManager/smtpConfig', '/api/v1/configurationmanager/SMTPCONFIG'])
        for (const [method, tail, headers] of FORMS) for (const [type, body] of BODIES) {
          mailIs('present'); writes = [];
          const r = await raw(method, `${base}${tail}`, { 'content-type': type, ...headers }, body);
          if (!mailSendsNow()) leaks.push(`${method} ${base}${tail} ${type} ${body} -> ${String(r.status)}`);
        }
      expect(leaks).to.deep.equal([]);
    });
  });

  it('the refusal agrees with a three-valued model (yes, no, unreadable) over generated policies and settings', async function () {
    this.timeout(120_000);
    const seed = Number(process.env.SIGN_IN_SEED ?? 20260101); let s = seed; const rnd = (n: number) => { s = (s * 1103515245 + 12345) % 2147483648; return Math.floor((s / 2147483648) * n); };
    type T = 'yes' | 'no' | '?'; const KINDS = ['otp', 'password', 'google', 'microsoft'];
    const or = (x: T[]): T => (x.includes('yes') ? 'yes' : x.includes('?') ? '?' : 'no'); const and = (x: T[]): T => (x.includes('no') ? 'no' : x.includes('?') ? '?' : 'yes');
    const PATH: Record<string, string> = { google: configPaths.auth.google, microsoft: configPaths.auth.microsoft, samlSso: configPaths.auth.sso };
    const wrong: string[] = [];
    for (let i = 0; i < 300; i += 1) {
      store.clear(); writes = [];
      // A method counts once per policy (removedSignInMethods.ts), so each is dealt to one step.
      const deck = [...KINDS].sort(() => rnd(3) - 1).slice(0, 1 + rnd(4)); const steps: string[][] = [[deck[0]!]]; for (const k of deck.slice(1)) if (steps.length < 3 && rnd(2)) steps.push([k]); else steps[rnd(steps.length)]!.push(k);
      const st: Record<string, T> = { password: 'yes', azureAd: 'no', oauth: 'no' };
      for (const m of ['google', 'microsoft', 'samlSso']) {
        const v = (['yes', 'no', '?', 'no'] as T[])[rnd(4)]!; st[m] = v;
        if (v === 'yes') store.set(PATH[m]!, seal(m === 'samlSso' ? { entryPoint: 'https://i' } : { clientId: 'c' })); else if (v === '?') store.set(PATH[m]!, 'not-ciphertext'); else if (rnd(2)) store.set(PATH[m]!, seal({ clientSecret: 'x' }));
      }
      const mail = (['yes', 'yes', 'yes', 'no', '?'] as T[])[rnd(5)]!; if (mail === '?') store.set(configPaths.smtp, 'not-ciphertext'); else mailIs(mail === 'yes' ? 'present' : 'off');
      policy = steps; const judged = (otp: T): T => and(steps.map((x) => or(x.map((m) => (m === 'otp' ? otp : st[m]!)))));
      const now = judged(mail); const after = judged('no');
      const want = !steps.flat().includes('otp') || now === 'no' || after === 'yes' ? 'go' : now === 'yes' && after === 'no' ? '400' : '503';
      const r = await deleteMail(); const got = r.status === 200 || (mail === '?' && r.status === 503) ? (r.status === 200 ? 'go' : '503') : String(r.status);
      // Deleting mail that can't be read is refused by the delete itself (503), so "go" and "503" can't be told apart there.
      if (want !== got && !(mail === '?' && got === '503')) wrong.push(`${JSON.stringify(steps)} mail ${mail} ${JSON.stringify(st)} want ${want} got ${got}`);
    }
    expect(wrong.slice(0, 5), `seed ${String(seed)}: ${String(wrong.length)} differ`).to.deep.equal([]);
  });

  it('a step that allows a password reads no settings, whatever the order; one without it still does', async () => {
    const { everyStepPassable } = await import('../../../src/modules/auth/utils/signInMethodsThatWork');
    const reads: string[] = [];
    const never = (what: string) => () => { reads.push(what); return new Promise<never>(() => undefined); };
    const settings = {
      mail: never('mail'),
      provider: (method: string) => never(method)(),
      adminHasPassword: async () => true,
    };
    const step = (...types: string[]) => ({ allowedMethods: types.map((type) => ({ type })) });
    const answer = (steps: ReturnType<typeof step>[]) =>
      Promise.race([everyStepPassable(steps, settings), new Promise((r) => setTimeout(r, 50, 'waiting'))]);

    expect(await answer([step('otp', 'google', 'password'), step('microsoft', 'samlSso', 'password')])).to.equal(true);
    expect(reads).to.deep.equal([]);
    expect(await answer([step('google', 'password'), step('otp')])).to.equal('waiting');
    expect(reads).to.deep.equal(['mail']);
  });

  it('everyStepPassable agrees with the same model over generated policies, repeated methods included', async () => {
    const { everyStepPassable } = await import('../../../src/modules/auth/utils/signInMethodsThatWork');
    type T = 'yes' | 'no' | '?'; const kinds = ['otp', 'password', 'google', 'microsoft', 'samlSso', 'azureAd', 'ldap', 'nonsense']; let s = Number(process.env.SIGN_IN_SEED ?? 20260101); const r = (n: number) => { s = (s * 1103515245 + 12345) % 2147483648; return Math.floor((s / 2147483648) * n); };
    const or = (x: T[]): T => (x.includes('yes') ? 'yes' : x.includes('?') ? '?' : 'no'); const and = (x: T[]): T => (x.includes('no') ? 'no' : x.includes('?') ? '?' : 'yes');
    for (let i = 0; i < 5000; i += 1) {
      const st: Record<string, T> = { password: 'yes', azureAd: 'no', ldap: 'no', nonsense: 'no' }; for (const m of ['otp', 'google', 'microsoft', 'samlSso']) st[m] = (['yes', 'no', '?'] as T[])[r(3)]!;
      const steps = Array.from({ length: r(4) }, () => Array.from({ length: r(4) }, () => kinds[r(kinds.length)]!));
      const want = and(steps.map((x) => or(x.map((m) => st[m]!)))); const fail = () => Promise.reject(new Error('unreadable'));
      const got = await everyStepPassable(steps.map((x) => ({ allowedMethods: x.map((type) => ({ type })) })), {
        mail: () => (st.otp === '?' ? fail() : Promise.resolve(st.otp === 'yes' ? { host: 'h', port: 25, fromEmail: 'a@example.invalid' } : { host: 'h', port: 25, fromEmail: 'a@example.invalid', enabled: false })),
        provider: (m) => (st[m] === '?' ? fail() : Promise.resolve(st[m] === 'yes' ? { clientId: 'c', entryPoint: 'e' } : {})),
        adminHasPassword: () => Promise.resolve(true),
      }).then((x): T => (x ? 'yes' : 'no'), (): T => '?');
      expect(got, `${JSON.stringify(steps)} ${JSON.stringify(st)}`).to.equal(want);
    }
  });

  // One case for each other way a workspace can be left with no working sign-in method.
  describe('other ways to be left without a way in', () => {
    const sso = { entryPoint: 'https://idp.example.com', certificate: 'c', emailKey: 'email' };
    const read = (path: string) => {
      const stored = store.get(path);
      const cfg = loadConfigurationManagerConfig();
      return stored ? (JSON.parse(EncryptionService.getInstance(cfg.algorithm, cfg.secretKey).decrypt(stored)) as Record<string, unknown>) : null;
    };
    /** What a sign-in would find now, judged here and not by the code under test: every step has a method that works. */
    const canSignIn = async () => {
      const filled = (v: unknown) => typeof v === 'string' && v.trim() !== '';
      const mail = read(configPaths.smtp);
      const sends = mail !== null && mail.enabled !== false;
      const works: Record<string, () => boolean> = {
        password: () => adminPassword || sends,
        otp: () => sends,
        google: () => filled(read(configPaths.auth.google)?.clientId),
        microsoft: () => filled(read(configPaths.auth.microsoft)?.clientId),
        samlSso: () => filled(read(configPaths.auth.sso)?.entryPoint),
      };
      return withoutRemovedSignInMethods(stepsOf(policy!) as never, await getSignInGate().unavailable())
        .steps.every((step) => step.allowedMethods.some(({ type }) => works[type]?.() ?? false));
    };
    afterEach(() => setSignInGate());
    // The lists as shipped: SAML is held by a licence, not removed.
    useSignInLists(['oauth'], { azureAd: 'microsoft' });

    const GOOGLE_ROUTE = '/api/v1/configurationManager/authConfig/google';
    const googleSet = () => store.set(configPaths.auth.google, seal({ clientId: 'cid' }));

    it('a client ID of spaces is refused, and the one stored stays', async () => {
      policy = [['google']]; googleSet();
      for (const path of ['google', 'microsoft']) {
        const r = await call('POST', `/api/v1/configurationManager/authConfig/${path}`, { clientId: '   ' });
        expect(r.status, `${path} ${r.text.slice(0, 200)}`).to.equal(400);
      }
      expect(writes).to.deep.equal([]);
      expect((await call('POST', GOOGLE_ROUTE, { clientId: 'other' })).status).to.equal(200);
    });

    it('password becomes the only method while nobody can have one and mail is off', async () => {
      mailIs('off'); policy = [['google']]; googleSet(); adminPassword = false;
      const r = await savePolicy([['password']]);
      expect(r.status, `${r.text.slice(0, 200)} saved ${JSON.stringify(policy)}`).to.equal(400);
      expect(r.text).to.contain('Password needs an administrator');
      expect(policy).to.deep.equal([['google']]);
    });

    for (const [why, arrange] of [
      ['an administrator has one', () => { mailIs('off'); adminPassword = true; }],
      ['mail can send the link to set one', () => { mailIs('present'); adminPassword = false; }],
    ] as const) {
      it(`password alone is accepted once ${why}`, async () => {
        policy = [['google']]; googleSet(); arrange();
        const r = await savePolicy([['password']]);
        expect(r.status, r.text.slice(0, 300)).to.equal(200);
      });
    }

    for (const removal of REMOVALS) {
      it(`${removal.name} is refused while no administrator has a password, and accepted once one does`, async () => {
        mailIs('present'); policy = [['password']]; adminPassword = false;
        const refused = await removal.run();
        expect(refused.status, refused.text).to.equal(400);
        expect(refused.text).to.contain('no administrator has a password');
        expect(writes).to.deep.equal([]);
        adminPassword = true;
        const r = await removal.run();
        expect(r.status, r.text).to.equal(200);
      });
    }

    it('held-back methods that cannot be told refuse a change with a 503, and nothing is stored', async () => {
      policy = [['samlSso', 'otp']];
      mailIs('present');
      // As a gate is asked to by a check that decides on a change: it raises instead of naming its methods.
      setSignInGate({
        unavailable: async (options) => {
          if (options?.strict) throw new Error('Connection terminated at db.internal');
          return ['samlSso'];
        },
      });
      try {
        for (const change of [() => switchMail(false), deleteMail, () => savePolicy([['otp']])]) {
          const r = await change();
          expect(r.status, r.text).to.equal(503);
          expect(r.text).to.contain('sign_in_check_failed').and.not.contain('db.internal');
        }
        expect(writes).to.deep.equal([]);
        expect(policy).to.deep.equal([['samlSso', 'otp']]);
      } finally {
        setSignInGate();
      }
    });

    it('an administrator check that cannot be made refuses with a 503, never a yes', async () => {
      mailIs('off'); policy = [['google']]; googleSet();
      (getUserRepository().listAdminIds as sinon.SinonStub).rejects(new Error('connection refused'));
      const r = await savePolicy([['password']]);
      expect(r.status, r.text).to.equal(503);
      expect(policy).to.deep.equal([['google']]);
    });

    it('a workspace locked out already is repaired: another method, a provider, or mail again', async () => {
      mailIs('off'); policy = [['password']]; adminPassword = false;
      expect((await call('POST', GOOGLE_ROUTE, { clientId: 'cid' })).status).to.equal(200);
      expect((await switchMail(true)).status).to.equal(200);
      mailIs('off');
      expect((await savePolicy([['google']])).status).to.equal(200);
    });

    // Sign-in offers password where a held method leaves a step with nothing that works; the mail check must see it.
    for (const [name, steps] of [
      ['a held method beside one never set up', [['samlSso', 'microsoft']]],
      ['a last step that is held, beside one never set up', [['microsoft', 'password'], ['otp'], ['google', 'samlSso']]],
    ] as const) {
      for (const removal of REMOVALS) {
        it(`${removal.name} is refused while password is offered for ${name} and only mail can give one`, async () => {
          setSignInGate({ unavailable: async () => ['samlSso'] });
          mailIs('present'); adminPassword = false; policy = steps.map((step) => [...step]);
          store.set(configPaths.auth.sso, seal({ entryPoint: 'https://idp.example.com', certificate: 'c' }));
          if (steps.length > 1) store.set(configPaths.auth.microsoft, seal({ clientId: 'cid' }));
          const r = await removal.run();
          expect(r.status, r.text.slice(0, 300)).to.equal(400);
          expect(writes).to.deep.equal([]);
        });
      }
    }

    it('two changes at once through different doors are never both made', async () => {
      for (let i = 0; i < 6; i += 1) {
        mailIs('present'); policy = [['google']]; googleSet(); adminPassword = false; writeDelayMs = 5;
        const changes = [() => savePolicy([['password']]), () => switchMail(false)];
        const all = await Promise.all((i % 2 === 0 ? changes : [...changes].reverse()).map((change) => change()));
        expect(await canSignIn(), all.map((r) => r.status).join()).to.equal(true);
        expect(all.filter((r) => r.status === 200)).to.have.length(1);
      }
    });

    it('no generated sequence of changes, through any door, ends with no administrator able to sign in', async function () {
      this.timeout(120_000);
      const seed = Number(process.env.SIGN_IN_SEED ?? Date.now() % 2147483647);
      let s = seed;
      const rnd = (n: number) => { s = (s * 1103515245 + 12345) % 2147483648; return Math.floor((s / 2147483648) * n); };
      const pick = <T>(of: readonly T[]): T => of[rnd(of.length)]!;
      const some = () => ['password', 'otp', 'google', 'microsoft', 'samlSso'].filter(() => rnd(3) === 0);
      const text = () => pick(['x', '', ' ']);
      const changes: Array<[string, () => Promise<{ status: number; text: string }>]> = [
        ['policy', () => savePolicy([some()])],
        ['google', () => call('POST', GOOGLE_ROUTE, { clientId: text() })],
        ['microsoft', () => call('POST', '/api/v1/configurationManager/authConfig/microsoft', { clientId: text() })],
        ['mail on', () => switchMail(true)],
        ['mail off', () => switchMail(false)],
        ['mail deleted', deleteMail],
        ['mail saved', saveMail],
      ];
      for (let run = 0; run < 25; run += 1) {
        store.clear(); adminPassword = rnd(2) === 0; mailIs(pick(['present', 'off', 'missing'] as const)); policy = [['password']];
        if (rnd(2)) googleSet();
        const done: string[] = [];
        for (let step = 0; step < 12; step += 1) {
          const could = await canSignIn();
          const [name, change] = pick(changes);
          const r = await change();
          done.push(`${name} ${String(r.status)} ${JSON.stringify(policy)}`);
          if (could) expect(await canSignIn(), `seed ${String(seed)} run ${String(run)}: ${done.join('; ')}`).to.equal(true);
        }
      }
    });

    describe('a licensed provider stops being offered', () => {
      let started: { authConfig: Array<{ allowedMethods: Array<{ type: string }> }> } | undefined;
      beforeEach(() => {
        started = undefined;
        sinon.stub(getOrgRepository(), 'getFirstLive').resolves({ _id: ORG } as never);
        Object.assign(accounts, { sessionService: { createSession: async (made: never) => { started = made; return { token: 't' }; } } });
        setOrgAuthConfigRepository({
          get: async () => ({ orgId: ORG, authSteps: stepsOf(policy!) }),
          getLive: async () => ({ orgId: ORG, authSteps: stepsOf(policy!) }),
        } as unknown as OrgAuthConfigRepository);
        store.set(configPaths.auth.sso, seal(sso));
        setSignInGate({ unavailable: async () => ['samlSso'] });
      });

      /** What the sign-in page is offered and what the session will accept, step by step, and whether password links are sent. */
      const signInPage = async () => {
        const answered: { allowedMethods?: string[]; isPasswordAuthEnabled?: boolean } = {};
        const res = { setHeader: () => undefined, json: (body: object) => { Object.assign(answered, body); } } as never;
        const failed: unknown[] = [];
        const next = (error: unknown) => { failed.push(error); };
        await accounts.initAuth({ body: { email: 'admin@example.invalid' } } as never, res, next);
        await accounts.hasPasswordMethod({ tokenPayload: { orgId: ORG } } as never, res, next);
        return {
          failed,
          offered: answered.allowedMethods,
          accepted: started?.authConfig.map((step) => step.allowedMethods.map((m) => m.type)),
          passwordLinks: answered.isPasswordAuthEnabled,
        };
      };

      it('lets mail be turned off while SAML is held back and offers password instead', async () => {
        policy = [['samlSso', 'otp']];
        mailIs('present');
        const r = await switchMail(false);
        expect(r.status, r.text).to.equal(200);
        const page = await signInPage();
        expect(page.failed).to.deep.equal([]);
        expect(page.offered).to.include('password');
      });

      it('offers password while nothing else in the step works, and stops when something does', async () => {
        policy = [['samlSso', 'otp']]; mailIs('off');
        expect(await signInPage()).to.deep.include({ offered: ['otp', 'password'], accepted: [['otp', 'password']], passwordLinks: true });
        mailIs('present');
        expect(await signInPage()).to.deep.include({ offered: ['otp'], accepted: [['otp']], passwordLinks: false });
        expect(policy, 'the saved policy is untouched').to.deep.equal([['samlSso', 'otp']]);
      });

      it('a second step left with nothing that works is not asked when the first already asks for password', async () => {
        policy = [['password'], ['samlSso', 'otp']]; mailIs('off');
        expect((await signInPage()).accepted).to.deep.equal([['password']]);
      });

      it('a setting that cannot be read is an error, not a reason to offer password', async () => {
        policy = [['samlSso', 'otp']]; store.set(configPaths.smtp, 'not-ciphertext');
        const page = await signInPage();
        expect(page.offered).to.equal(undefined);
        expect(page.failed).to.not.have.length(0);
      });

      it('nothing is added when no method is held back, though none works', async () => {
        setSignInGate(); policy = [['otp']]; mailIs('off');
        expect((await signInPage()).accepted).to.deep.equal([['otp']]);
      });
    });
  });
});
