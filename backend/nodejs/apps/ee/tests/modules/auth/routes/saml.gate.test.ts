// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

// SAML is offered only while the licence key covers `sso`. Each test here starts
// from an install the gate holds SAML back on, so it fails without the gate.

import 'reflect-metadata';
import { expect } from 'chai';
import { generateKeyPairSync, sign, type KeyObject } from 'crypto';
import express from 'express';
import type { Server } from 'http';
import type { AddressInfo } from 'net';
import sinon from 'sinon';
import { Container } from 'inversify';
import { PUBLIC_URL_ENV } from '../../../../../src/ee/modules/license/license-binding';
import { licenceSignInGate } from '../../../../../src/ee/modules/license/license-boot';
import { licenseSigningInput } from '../../../../../src/ee/modules/license/license-codec';
import { useLicenseKeysForTesting } from '../../../../../src/ee/modules/license/license-keys';
import { DEFAULT_GRACE_DAYS } from '../../../../../src/ee/modules/license/license-policy';
import {
  LICENSE_FILES_KEY,
  type LicenseStore,
} from '../../../../../src/ee/modules/license/license.service';
import {
  LICENSE_FORMAT,
  type LicensePayload,
} from '../../../../../src/ee/modules/license/license.types';
import {
  mountSaml,
  SAML_NOT_AVAILABLE,
} from '../../../../../src/ee/modules/auth/routes/saml.routes';
import { setSignInGate } from '../../../../../src/libs/edition/sign-in-gate';
import { samlAcsUrl } from '../../../../../src/ee/modules/auth/controller/saml.controller';
import {
  makeOrgContext,
  runWithOrgContext,
} from '../../../../../src/libs/context/orgContext';
import { ErrorMiddleware } from '../../../../../src/libs/middlewares/error.middleware';
import { setOrgRepository } from '../../../../../src/libs/repositories/org';
import { setOrgAuthConfigRepository } from '../../../../../src/libs/repositories/org-auth-config';
import { UserAccountController } from '../../../../../src/modules/auth/controller/userAccount.controller';
import {
  createOrgAuthConfigRouter,
  SAML_KEPT_IN_ONE_STEP,
  signInMethodUnavailable,
} from '../../../../../src/modules/auth/routes/orgAuthConfig.routes';
import { SSO_AUTH_CONFIG_PATH } from '../../../../../src/modules/auth/services/cm.service';
import { mailConfigInternalUrl } from '../../../../../src/modules/user_management/constants/constants';
import { withoutRemovedSignInMethods } from '../../../../../src/modules/auth/utils/removedSignInMethods';
import * as userAdmin from '../../../../../src/modules/user_management/services/user-admin.service';
import * as adminPassword from '../../../../../src/modules/auth/utils/adminPassword';

const DAY_MS = 24 * 60 * 60 * 1000;
const ADDRESS = 'https://pipeshub.license.test';
const ORG = '507f1f77bcf86cd799439012';
const ADMIN = '507f1f77bcf86cd799439013';
const MAIL = { host: 'smtp.example.com', port: 587, fromEmail: 'a@example.com' };
const SSO_SETTINGS = {
  entryPoint: 'https://idp.example.com/sso',
  certificate: 'MIIC',
  emailKey: 'email',
  samlPlatform: 'Okta',
  enableJit: true,
};

class MemoryStore implements LicenseStore {
  data = new Map<string, string>();
  failing = false;
  async read(key: string): Promise<unknown> {
    if (this.failing) throw new Error('store down');
    const value = this.data.get(key);
    return value === undefined ? null : JSON.parse(value);
  }
  async write(key: string, value: unknown): Promise<void> {
    this.data.set(key, JSON.stringify(value));
  }
}

type Steps = Array<{ order: number; allowedMethods: Array<{ type: string }> }>;

describe('ee/auth SAML licence gate', () => {
  let privateKey: KeyObject;
  let restoreKeys: () => void;
  let previousAddress: string | undefined;
  let store: MemoryStore;
  let steps: Steps;
  let replaceSteps: sinon.SinonStub;
  let kvSet: sinon.SinonStub;
  let cmGetConfig: sinon.SinonStub;
  let redeem: sinon.SinonStub;
  let controller: UserAccountController;
  let server: Server;
  let baseUrl: string;

  /** Installs one key; `features` undefined leaves the field out, as a normal key does, so its plan decides. */
  const install = async (
    features: string[] | undefined,
    { endsInDays = 90 }: { endsInDays?: number } = {},
  ): Promise<void> => {
    const now = Date.now();
    const license: LicensePayload = {
      version: 1,
      licenseId: 'lic_sso_gate',
      licensee: 'Example Org',
      type: 'pro',
      seats: 'unlimited',
      startDate: new Date(now - 100 * DAY_MS).toISOString(),
      endDate: new Date(now + endsInDays * DAY_MS).toISOString(),
      issuedAt: new Date(now - 100 * DAY_MS).toISOString(),
      url: ADDRESS,
      ...(features ? { features } : {}),
    };
    await store.write(LICENSE_FILES_KEY, {
      licenses: [
        {
          format: LICENSE_FORMAT,
          keyId: 'test-key',
          license,
          signature: sign(
            null,
            licenseSigningInput(license),
            privateKey,
          ).toString('base64url'),
        },
      ],
    });
  };
  const lapse = () => store.data.delete(LICENSE_FILES_KEY);
  const gate = licenceSignInGate;

  const initAuth = async () => {
    const res: any = { setHeader: sinon.stub(), json: sinon.stub() };
    const next = sinon.stub();
    await controller.initAuth(
      { body: { email: 'ada@example.com' } } as never,
      res,
      next,
    );
    expect(next.called, String(next.firstCall?.args[0])).to.equal(false);
    return res.json.firstCall.args[0] as {
      allowedMethods: string[];
      authProviders: Record<string, unknown>;
    };
  };

  const call = async (method: string, path: string, body?: unknown) => {
    const res = await fetch(`${baseUrl}${path}`, {
      method,
      headers: { 'content-type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const text = await res.text();
    return { status: res.status, text };
  };

  let previousSecret: string | undefined;

  before(async () => {
    // The SAML settings are saved encrypted, like every other sign-in setting.
    previousSecret = process.env.SECRET_KEY;
    process.env.SECRET_KEY = 'saml-gate-test-secret-key-0123456789abcdef';
    const pair = generateKeyPairSync('ed25519');
    privateKey = pair.privateKey;
    restoreKeys = useLicenseKeysForTesting([
      pair.publicKey.export({ format: 'pem', type: 'spki' }),
    ]);
    previousAddress = process.env[PUBLIC_URL_ENV];
    process.env[PUBLIC_URL_ENV] = ADDRESS;
  });

  after(() => {
    restoreKeys();
    if (previousSecret === undefined) delete process.env.SECRET_KEY;
    else process.env.SECRET_KEY = previousSecret;
    if (previousAddress === undefined) delete process.env[PUBLIC_URL_ENV];
    else process.env[PUBLIC_URL_ENV] = previousAddress;
  });

  beforeEach(async () => {
    store = new MemoryStore();
    setSignInGate(gate(store));
    steps = [
      { order: 1, allowedMethods: [{ type: 'samlSso' }, { type: 'otp' }] },
    ];
    replaceSteps = sinon
      .stub()
      .callsFake(async (_orgId: string, next: Steps) => {
        steps = next;
        return { _id: 'cfg', orgId: ORG, authSteps: steps };
      });
    setOrgRepository({ getFirstLive: async () => ({ _id: ORG }) } as never);
    setOrgAuthConfigRepository({
      get: async () => ({ _id: 'cfg', orgId: ORG, authSteps: steps }),
      getLive: async () => ({ _id: 'cfg', orgId: ORG, authSteps: steps }),
      replaceSteps,
    } as never);
    sinon.stub(userAdmin, 'isUserOrgAdmin').resolves(true);
    // A step that allows a password asks whether an administrator has one.
    sinon.stub(adminPassword, 'anAdminHasPassword').resolves(true);

    cmGetConfig = sinon
      .stub()
      .callsFake(async (_backend: string, path: string) => ({
        statusCode: 200,
        // Mail works, so emailed codes and password links can be sent.
        data: { [SSO_AUTH_CONFIG_PATH]: SSO_SETTINGS, [mailConfigInternalUrl]: MAIL }[path] ?? {},
      }));
    const logger: any = { info() {}, warn() {}, error() {}, debug() {} };
    const config: any = {
      cmBackend: 'http://cm',
      scopedJwtSecret: 'scoped',
      jwtSecret: 'jwt',
      frontendUrl: 'http://frontend',
      authBackend: 'http://auth',
    };
    const sessionService: any = {
      createSession: sinon
        .stub()
        .callsFake(async (s: object) => ({ ...s, token: 'sess' })),
      getSession: sinon.stub().resolves(null),
    };
    controller = new UserAccountController(
      ...([
        config,
        { checkAdminUser: async () => ({ statusCode: 200 }) },
        {},
        sessionService,
        { getConfig: cmGetConfig },
        logger,
        {},
        {},
      ] as unknown as ConstructorParameters<typeof UserAccountController>),
    );

    kvSet = sinon.stub().resolves(true);
    redeem = sinon.stub().resolves({ accessToken: 'a', refreshToken: 'r' });
    const container = new Container();
    container.bind('Logger').toConstantValue(logger);
    container.bind('AppConfig').toConstantValue(config);
    container.bind('SessionService').toConstantValue(sessionService);
    container.bind('UserAccountController').toConstantValue(controller);
    container.bind('JitProvisioningService').toConstantValue({});
    container
      .bind('ConfigurationManagerService')
      .toConstantValue({ getConfig: cmGetConfig });
    container
      .bind('KeyValueStoreService')
      // The settings save is a compare-and-set (updateConfig); either write counts as the one write.
      .toConstantValue({ get: async () => null, set: kvSet, compareAndSet: kvSet });
    container.bind('AuthMiddleware').toConstantValue({
      authenticate: (req: any, _res: unknown, next: () => void) => {
        req.user = { userId: ADMIN, orgId: ORG };
        // As the real middleware does: the request runs as the signed-in admin's org.
        runWithOrgContext(
          makeOrgContext({
            orgId: ORG,
            userId: ADMIN,
            kind: 'user',
            source: 'jwt',
          }),
          next,
        );
      },
      scopedTokenValidator:
        () => (_req: unknown, _res: unknown, next: () => void) =>
          next(),
    });
    container.bind('SamlController').toConstantValue({
      signInViaSAML: async (_req: unknown, res: express.Response) => {
        res.status(200).send('to the identity provider');
      },
      registerSamlStrategy: () => undefined,
    });
    container
      .bind('SamlDesktopHandoffService')
      .toConstantValue({ issue: sinon.stub(), redeem });

    const app = express();
    app.use(express.json());
    mountSaml(app, container);
    app.use('/api/v1/orgAuthConfig', createOrgAuthConfigRouter(container));
    app.use(ErrorMiddleware.handleError());
    server = await new Promise<Server>((resolve) => {
      const s = app.listen(0, '127.0.0.1', () => resolve(s));
    });
    baseUrl = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
  });

  afterEach(async () => {
    sinon.restore();
    setSignInGate();
    setOrgRepository();
    setOrgAuthConfigRepository();
    await new Promise<void>((resolve) => server.close(() => resolve()));
  });

  describe('what the gate holds back', () => {
    it('holds SAML back without a key, past grace, and with a key that names other features only', async () => {
      expect(await gate(store).unavailable()).to.deep.equal(['samlSso']);
      await install(['sso'], { endsInDays: -(DEFAULT_GRACE_DAYS + 1) });
      expect(await gate(store).unavailable()).to.deep.equal(['samlSso']);
      await install(['permissionSync']);
      expect(await gate(store).unavailable()).to.deep.equal(['samlSso']);
    });

    it('offers SAML with a key that names sso, a key without a features list, and a key in its grace', async () => {
      expect(await gate(store).unavailable()).to.deep.equal(['samlSso']);
      for (const [features, endsInDays] of [
        [['sso'], 90],
        [undefined, 90],
        [['sso'], -1],
      ] as const) {
        await install(features ? [...features] : undefined, { endsInDays });
        expect(
          await gate(store).unavailable(),
          JSON.stringify(features),
        ).to.deep.equal([]);
      }
    });

    it('holds SAML back when the licence cannot be read', async () => {
      await install(['sso']);
      store.failing = true;
      expect(await gate(store).unavailable()).to.deep.equal(['samlSso']);
    });
  });

  describe('sign-in', () => {
    it('leaves SAML out of the sign-in page without a key, keeps OTP, and offers SAML once a key covers it', async () => {
      let started = await initAuth();
      // OTP still works in SAML's step, so no password is added beside it.
      expect(started.allowedMethods).to.deep.equal(['otp']);
      expect(started.authProviders).to.not.have.property('saml');
      expect(
        cmGetConfig.args.some((args) => args[1] === SSO_AUTH_CONFIG_PATH),
      ).to.equal(false);

      await install(['sso']);
      started = await initAuth();
      expect(started.allowedMethods).to.deep.equal(['samlSso', 'otp']);
      // Only the button's label leaves the server.
      expect(started.authProviders.saml).to.deep.equal({
        samlPlatform: 'Okta',
      });
    });

    it('offers password sign-in when a SAML-only workspace has no key, so nobody is locked out', async () => {
      steps = [{ order: 1, allowedMethods: [{ type: 'samlSso' }] }];
      expect((await initAuth()).allowedMethods).to.deep.equal(['password']);
      await install(undefined);
      expect((await initAuth()).allowedMethods).to.deep.equal(['samlSso']);
    });

    it('answers every SAML route with "not available" without a key or past grace, and serves them with one', async () => {
      const routes: Array<[string, string, unknown?]> = [
        ['GET', '/api/v1/saml/signIn?sessionToken=sess'],
        ['POST', '/api/v1/saml/signIn/callback', {}],
        ['POST', '/api/v1/saml/exchange', { code: 'c' }],
        [
          'POST',
          '/api/v1/saml/desktop/exchange',
          { code: 'c', codeVerifier: 'v' },
        ],
        ['GET', '/api/v1/configurationManager/authConfig/sso'],
        ['POST', '/api/v1/configurationManager/authConfig/sso', SSO_SETTINGS],
      ];
      for (const keyed of [false, true]) {
        if (keyed) await install(['sso'], { endsInDays: -(DEFAULT_GRACE_DAYS + 1) });
        for (const [method, path, body] of routes) {
          const { status, text } = await call(method, path, body);
          expect(status, `${method} ${path}`).to.equal(403);
          expect(JSON.parse(text).error.message, `${method} ${path}`).to.equal(
            SAML_NOT_AVAILABLE,
          );
        }
      }
      expect(redeem.called).to.equal(false);
      expect(kvSet.called).to.equal(false);

      await install(['sso']);
      expect(
        (await call('GET', '/api/v1/saml/signIn?sessionToken=sess')).status,
      ).to.equal(200);
      expect(
        (await call('POST', '/api/v1/saml/exchange', { code: 'c' })).status,
      ).to.equal(200);
      expect(
        (await call('GET', '/api/v1/configurationManager/authConfig/sso'))
          .status,
      ).to.equal(200);
      expect(
        (
          await call(
            'POST',
            '/api/v1/configurationManager/authConfig/sso',
            SSO_SETTINGS,
          )
        ).status,
      ).to.equal(200);
      expect(kvSet.calledOnce).to.equal(true);
    });

    it('refuses SAML settings that are only spaces or certificate markers, and stores nothing', async () => {
      await install(['sso']);
      for (const blank of [
        { entryPoint: '  ' },
        { certificate: ' \n ' },
        { certificate: '-----BEGIN CERTIFICATE-----\n-----END CERTIFICATE-----' },
      ]) {
        const { status } = await call('POST', '/api/v1/configurationManager/authConfig/sso', {
          ...SSO_SETTINGS,
          ...blank,
        });
        expect(status, JSON.stringify(blank)).to.equal(400);
      }
      expect(kvSet.called).to.equal(false);
    });
  });

  describe('the address to register at the identity provider', () => {
    it('is the one the sign-in request names, on the public URL', async () => {
      await install(['sso']);
      const read = await call(
        'GET',
        '/api/v1/configurationManager/authConfig/sso',
      );
      expect(read.status).to.equal(200);
      const { acsUrl } = JSON.parse(read.text) as { acsUrl?: string };
      expect(acsUrl).to.equal('http://frontend/api/v1/saml/signIn/callback');
      expect(acsUrl).to.equal(samlAcsUrl('http://frontend/'));
    });
  });

  describe('auth settings', () => {
    it('hides SAML and refuses to turn it on without a key; allows both with one', async () => {
      let read = await call('GET', '/api/v1/orgAuthConfig/authMethods');
      expect(read.status).to.equal(200);
      expect(JSON.parse(read.text)).to.deep.equal({
        authMethods: [{ order: 1, allowedMethods: [{ type: 'otp' }] }],
        unavailableMethods: ['samlSso'],
      });
      const withSaml = {
        authMethod: [
          {
            order: 1,
            allowedMethods: [{ type: 'samlSso' }, { type: 'password' }],
          },
        ],
      };
      const refused = await call(
        'POST',
        '/api/v1/orgAuthConfig/updateAuthMethod',
        withSaml,
      );
      expect(refused.status).to.equal(403);
      expect(JSON.parse(refused.text).error.message).to.equal(
        signInMethodUnavailable('samlSso'),
      );
      expect(replaceSteps.called).to.equal(false);

      // Password and OTP are never held back.
      const plain = {
        authMethod: [
          { order: 1, allowedMethods: [{ type: 'password' }, { type: 'otp' }] },
        ],
      };
      expect(
        (await call('POST', '/api/v1/orgAuthConfig/updateAuthMethod', plain))
          .status,
      ).to.equal(200);

      await install(['sso']);
      expect(
        (await call('POST', '/api/v1/orgAuthConfig/updateAuthMethod', withSaml))
          .status,
      ).to.equal(200);
      read = await call('GET', '/api/v1/orgAuthConfig/authMethods');
      expect(JSON.parse(read.text)).to.deep.equal({
        authMethods: withSaml.authMethod,
        unavailableMethods: [],
      });
    });
  });

  describe('a saved SAML configuration', () => {
    it('stays untouched while the key lapses and works again once a key is entered', async () => {
      await install(['sso']);
      expect((await initAuth()).allowedMethods).to.deep.equal([
        'samlSso',
        'otp',
      ]);
      const saved = JSON.stringify(steps);

      lapse();
      expect((await initAuth()).allowedMethods).to.deep.equal(['otp']);
      expect(
        (await call('GET', '/api/v1/orgAuthConfig/authMethods')).status,
      ).to.equal(200);
      // Reading never writes: neither the policy nor the SAML settings change.
      expect(replaceSteps.called).to.equal(false);
      expect(kvSet.called).to.equal(false);
      expect(JSON.stringify(steps)).to.equal(saved);
      // The start-up migration rewrites removed methods only; SAML is not one.
      expect(withoutRemovedSignInMethods(steps).changed).to.equal(false);

      await install(['sso']);
      const started = await initAuth();
      expect(started.allowedMethods).to.deep.equal(['samlSso', 'otp']);
      expect(started.authProviders.saml).to.deep.equal({
        samlPlatform: 'Okta',
      });
    });

    it('stays in the policy when an admin saves while SAML is held back, and is offered again once a key is entered', async () => {
      steps = [
        { order: 1, allowedMethods: [{ type: 'otp' }, { type: 'samlSso' }] },
      ];
      // The admin sees only OTP, turns on password and saves password and OTP.
      const saved = await call(
        'POST',
        '/api/v1/orgAuthConfig/updateAuthMethod',
        {
          authMethod: [
            {
              order: 1,
              allowedMethods: [{ type: 'password' }, { type: 'otp' }],
            },
          ],
        },
      );
      expect(saved.status).to.equal(200);
      // SAML is kept where it was: second in the first step.
      expect(steps).to.deep.equal([
        {
          order: 1,
          allowedMethods: [
            { type: 'password' },
            { type: 'samlSso' },
            { type: 'otp' },
          ],
        },
      ]);
      expect((await initAuth()).allowedMethods).to.deep.equal([
        'password',
        'otp',
      ]);

      await install(['sso']);
      expect((await initAuth()).allowedMethods).to.deep.equal([
        'password',
        'samlSso',
        'otp',
      ]);
    });

    it('refuses to save over a stored password-then-SAML policy, which the page shows as one step', async () => {
      steps = [
        { order: 1, allowedMethods: [{ type: 'password' }] },
        { order: 2, allowedMethods: [{ type: 'samlSso' }] },
      ];
      const before = JSON.stringify(steps);
      const refused = await call(
        'POST',
        '/api/v1/orgAuthConfig/updateAuthMethod',
        {
          authMethod: [{ order: 1, allowedMethods: [{ type: 'password' }] }],
        },
      );
      expect(refused.status).to.equal(400);
      expect(JSON.parse(refused.text).error.message).to.equal(
        SAML_KEPT_IN_ONE_STEP,
      );
      expect(replaceSteps.called).to.equal(false);
      expect(JSON.stringify(steps)).to.equal(before);
    });

    it('refuses a policy of more than one step while a held-back SAML is saved, and changes nothing', async () => {
      const before = JSON.stringify(steps);
      const refused = await call(
        'POST',
        '/api/v1/orgAuthConfig/updateAuthMethod',
        {
          authMethod: [
            { order: 1, allowedMethods: [{ type: 'password' }] },
            { order: 2, allowedMethods: [{ type: 'otp' }] },
          ],
        },
      );
      expect(refused.status).to.equal(400);
      expect(JSON.parse(refused.text).error.message).to.equal(
        SAML_KEPT_IN_ONE_STEP,
      );
      expect(replaceSteps.called).to.equal(false);
      expect(JSON.stringify(steps)).to.equal(before);
    });
  });
});
