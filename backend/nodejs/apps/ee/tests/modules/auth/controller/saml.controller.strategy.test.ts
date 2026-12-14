// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import passport from 'passport';
import {
  SamlController,
  SAML_LOGOUT_UNSUPPORTED_MESSAGE,
  SAML_MAX_ASSERTION_AGE_MS,
  samlCacheProvider,
} from '../../../../../src/ee/modules/auth/controller/saml.controller';
import { AuthMethodType } from '../../../../../src/modules/auth/types/auth-method';
import { ConfigurationManagerServiceCommand } from '../../../../../src/libs/commands/configuration_manager/cm.service.command';
import {
  BadRequestError,
  ForbiddenError,
  InternalServerError,
  NotFoundError,
  UnauthorizedError,
} from '../../../../../src/libs/errors/http.errors';
import { setOrgRepository } from '../../../../../src/libs/repositories/org';
import { setOrgAuthConfigRepository } from '../../../../../src/libs/repositories/org-auth-config';
import { InProcessCacheService } from '../../../../../src/libs/services/redis.service';

const ORG = '64b000000000000000005a01';
const OTHER = '64b000000000000000005a02';
const CHALLENGE = 'E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM';
const SAML_ONLY = [
  { order: 1, allowedMethods: [{ type: AuthMethodType.SAML_SSO }] },
];

const relay = (value: unknown) =>
  Buffer.from(JSON.stringify(value)).toString('base64');
const config = {
  cmBackend: 'http://cm',
  scopedJwtSecret: 'secret',
  authBackend: 'http://auth',
  frontendUrl: 'http://fe',
  samlIssuer: 'pipeshub',
};

describe('ee/auth/SamlController: per-request IdP settings, replay protection and the email attribute', () => {
  let logger: {
    info: sinon.SinonStub;
    warn: sinon.SinonStub;
    error: sinon.SinonStub;
    debug: sinon.SinonStub;
  };
  let session: { getSession: sinon.SinonStub };
  let cache: InProcessCacheService;
  let controller: SamlController;
  /** The configuration store every "API process" reads. */
  let saved: Record<string, unknown> | null;
  let policy: unknown;
  let passportUse: sinon.SinonStub;

  const make = () =>
    new SamlController(
      config as never,
      logger as never,
      session as never,
      cache,
    );

  beforeEach(() => {
    logger = {
      info: sinon.stub(),
      warn: sinon.stub(),
      error: sinon.stub(),
      debug: sinon.stub(),
    };
    session = {
      getSession: sinon
        .stub()
        .resolves({ orgId: ORG, authConfig: SAML_ONLY, currentStep: 0 }),
    };
    cache = new InProcessCacheService();
    controller = make();
    saved = {
      certificate: 'cert-1',
      entryPoint: 'https://idp/1',
      emailKey: 'upn',
    };
    policy = { _id: 'cfg', orgId: ORG, authSteps: SAML_ONLY };
    setOrgRepository({ getFirstLive: async () => ({ _id: ORG }) } as never);
    setOrgAuthConfigRepository({ getLive: async () => policy } as never);
    sinon
      .stub(ConfigurationManagerServiceCommand.prototype, 'execute')
      .callsFake(
        async () =>
          (saved === null
            ? { statusCode: 500, data: {} }
            : { statusCode: 200, data: saved }) as never,
      );
    passportUse = sinon.stub(passport, 'use');
  });

  afterEach(() => {
    sinon.restore();
    setOrgRepository();
    setOrgAuthConfigRepository();
  });

  describe('the options each request is checked with', () => {
    it('turn on replay protection: InResponseTo when present, each assertion once, a bounded age, signed assertions', async () => {
      const req: any = { body: {}, query: {} };
      const options = await controller.samlOptionsFor(req);
      expect(options).to.include({
        validateInResponseTo: 'ifPresent',
        rejectReplayedAssertions: true,
        maxAssertionAgeMs: SAML_MAX_ASSERTION_AGE_MS,
        wantAssertionsSigned: true,
        // Names no request in its assertion, so the whole Response must be signed.
        wantAuthnResponseSigned: true,
        issuer: 'pipeshub',
        // The public URL the settings page shows, never the internal auth address.
        callbackUrl: 'http://fe/api/v1/saml/signIn/callback',
      });
      expect(SAML_MAX_ASSERTION_AGE_MS).to.be.greaterThan(0);
      // One provider on the shared cache, the same object on every request.
      const again = await controller.samlOptionsFor({
        body: {},
        query: {},
      } as never);
      expect(again.cacheProvider).to.equal(options.cacheProvider);
      expect(options.cacheProvider.saveIfAbsentAsync).to.be.a('function');
      expect(options.cacheProvider.consumeAsync).to.be.a('function');
      expect(options.generateUniqueId).to.equal(undefined);
    });

    it('let only an assertion that names its request skip the Response signature', async () => {
      const response = (assertion: string) =>
        Buffer.from(
          `<samlp:Response xmlns:samlp="p"><saml:Assertion xmlns:saml="a">${assertion}</saml:Assertion></samlp:Response>`,
        ).toString('base64');
      const answering: any = {
        body: {
          SAMLResponse: response(
            '<saml:SubjectConfirmationData InResponseTo="_r1"/>',
          ),
        },
        query: {},
      };
      expect(
        (await controller.samlOptionsFor(answering)).wantAuthnResponseSigned,
      ).to.equal(false);
      expect(answering.samlIdp.responseSigned).to.equal(false);
      const unsolicited: any = {
        body: { SAMLResponse: response('<saml:SubjectConfirmationData/>') },
        query: {},
      };
      expect(
        (await controller.samlOptionsFor(unsolicited)).wantAuthnResponseSigned,
      ).to.equal(true);
      expect(unsolicited.samlIdp.responseSigned).to.equal(true);
    });

    it('send the AuthnRequest under the ID its started sign-in was saved under', async () => {
      const options = await controller.samlOptionsFor({
        body: {},
        query: {},
        samlRequestId: '_abc',
      } as never);
      expect(options.generateUniqueId?.()).to.equal('_abc');
    });

    it('come from the settings saved now, for every API process, with no reload after a save', async () => {
      const podA = make();
      const podB = make();
      expect(
        (await podA.samlOptionsFor({ body: {}, query: {} } as never)).idpCert,
      ).to.equal('cert-1');
      expect(
        (await podB.samlOptionsFor({ body: {}, query: {} } as never)).idpCert,
      ).to.equal('cert-1');
      // An admin saves new settings through one process.
      saved = {
        certificate: 'cert-2',
        entryPoint: 'https://idp/2',
        emailKey: 'mail',
      };
      for (const pod of [podA, podB]) {
        const req: any = { body: {}, query: {} };
        const options = await pod.samlOptionsFor(req);
        expect(options).to.include({
          idpCert: 'cert-2',
          entryPoint: 'https://idp/2',
        });
        expect(req.samlIdp).to.deep.equal({
          orgId: ORG,
          emailKey: 'mail',
          responseSigned: true,
        });
      }
    });

    it('refuse an organisation without complete settings', async () => {
      saved = { certificate: 'cert', entryPoint: '', emailKey: 'upn' };
      await controller.samlOptionsFor({ body: {}, query: {} } as never).then(
        () => expect.fail('accepted'),
        (err: Error) =>
          expect(err.message).to.equal(
            `SAML is not configured for organization ${ORG}`,
          ),
      );
      saved = null;
      await controller.samlOptionsFor({ body: {}, query: {} } as never).then(
        () => expect.fail('accepted'),
        (err: Error) => expect(err.message).to.include('not configured'),
      );
    });

    it('use the install organisation, whose settings these are, whatever RelayState names', async () => {
      const named: any = {
        body: { RelayState: relay({ orgId: OTHER }) },
        query: {},
      };
      await controller.samlOptionsFor(named);
      expect(named.samlIdp.orgId).to.equal(ORG);
      const tile: any = { body: {}, query: {} };
      await controller.samlOptionsFor(tile);
      expect(tile.samlIdp.orgId).to.equal(ORG);
    });
  });

  describe('the registered strategy', () => {
    const strategy = () => {
      controller.registerSamlStrategy();
      return passportUse.lastCall.args[0];
    };
    const options = (s: any, req: unknown) =>
      new Promise<{ err: Error | null; opts?: any }>((resolve) =>
        s._options.getSamlOptions(req, (err: Error | null, opts?: unknown) =>
          resolve({ err, opts }),
        ),
      );

    it('hands node-saml the settings read for the request, and reports a failure as an error', async () => {
      const s = strategy();
      expect(s._options.passReqToCallback).to.equal(true);
      expect((await options(s, { body: {}, query: {} })).opts.idpCert).to.equal(
        'cert-1',
      );
      saved = null;
      expect(
        (await options(s, { body: {}, query: {} })).err?.message,
      ).to.include('not configured');
      expect((await options(s, null)).err).to.be.instanceOf(Error);
    });

    it('tags the verified profile with the organisation whose IdP checked it, not the one RelayState names', async () => {
      const s = strategy();
      const done = sinon.stub();
      const profile: Record<string, unknown> = { nameID: 'ada@example.com' };
      await s._signonVerify(
        {
          body: { RelayState: relay({ orgId: OTHER }) },
          samlIdp: { orgId: ORG, emailKey: 'upn' },
        },
        profile,
        done,
      );
      expect(done.firstCall.args).to.deep.equal([
        null,
        { nameID: 'ada@example.com', orgId: ORG },
      ]);
    });

    it('refuses every IdP logout request', () => {
      const done = sinon.stub();
      strategy()._logoutVerify({}, {}, done);
      expect(done.firstCall.args[0].message).to.equal(
        SAML_LOGOUT_UNSUPPORTED_MESSAGE,
      );
    });
  });

  describe('signInViaSAML refusals', () => {
    async function signIn(query: Record<string, unknown>) {
      const req: any = { query, body: {}, headers: {} };
      const next = sinon.stub();
      await controller.signInViaSAML(req, {} as never, next);
      return { req, error: next.firstCall?.args[0] as Error | undefined };
    }

    it('requires a session token', async () => {
      const { error } = await signIn({});
      expect(error).to.be.instanceOf(BadRequestError);
      expect(session.getSession.called).to.equal(false);
    });

    it('refuses an expired session or one without an org', async () => {
      session.getSession.resolves(null);
      expect((await signIn({ sessionToken: 'gone' })).error).to.be.instanceOf(
        UnauthorizedError,
      );
      session.getSession.resolves({ userId: 'u1' });
      expect((await signIn({ sessionToken: 'no-org' })).error).to.be.instanceOf(
        UnauthorizedError,
      );
    });

    it('refuses an org without an auth configuration', async () => {
      policy = null;
      expect((await signIn({ sessionToken: 'sess' })).error).to.be.instanceOf(
        NotFoundError,
      );
    });

    it('refuses an org that does not allow SAML in any step', async () => {
      for (const authSteps of [
        undefined,
        [{}],
        [{ allowedMethods: [{ type: 'password' }] }],
      ]) {
        policy = { _id: 'cfg', orgId: ORG, authSteps };
        const { error } = await signIn({ sessionToken: 'sess' });
        expect(error, JSON.stringify(authSteps)).to.be.instanceOf(
          ForbiddenError,
        );
      }
    });

    it('refuses an org that allows SAML but has no complete IdP settings, and starts nothing', async () => {
      saved = { certificate: 'cert', entryPoint: '', emailKey: 'upn' };
      const { error, req } = await signIn({ sessionToken: 'sess' });
      expect(error).to.be.instanceOf(InternalServerError);
      expect(req.query.RelayState).to.equal(undefined);
      expect(req.samlRequestId).to.equal(undefined);
    });

    it('ignores a client value other than web or desktop, along with its challenge', async () => {
      sinon.stub(passport, 'authenticate').returns(sinon.stub() as never);
      const { req } = await signIn({
        sessionToken: 'sess',
        client: 'mobile',
        code_challenge: CHALLENGE,
      });
      expect(
        JSON.parse(
          Buffer.from(req.query.RelayState, 'base64').toString('utf8'),
        ),
      ).to.deep.equal({});
      expect(
        await controller.takeStartedRequest(req.samlRequestId),
      ).to.deep.equal({ orgId: ORG, sessionToken: 'sess' });
      expect(await controller.takeStartedRequest(req.samlRequestId)).to.equal(
        null,
      );
    });
  });

  describe('the email attribute', () => {
    it('is the attribute the admin configured, and only that one', () => {
      expect(
        controller.getSamlEmail(
          { upn: 'ada@example.com', email: 'other@example.com' },
          'upn',
        ),
      ).to.equal('ada@example.com');
      expect(
        controller.getSamlEmail({ upn: ['ada@example.com'] }, 'upn'),
      ).to.equal('ada@example.com');
    });

    it('refuses a missing or non-email value instead of falling back to another claim', () => {
      expect(
        controller.getSamlEmail(
          { upn: 'not-an-email', mail: 'mail@example.com' },
          'upn',
        ),
      ).to.equal(null);
      expect(
        controller.getSamlEmail(
          { mail: 'mail@example.com', nameID: 'id@example.com' },
          'upn',
        ),
      ).to.equal(null);
      expect(
        controller.getSamlEmail(
          { upn: ['a@example.com', 'b@example.com'] },
          'upn',
        ),
      ).to.equal(null);
    });
  });

  describe('the cache node-saml keeps request and assertion IDs in', () => {
    it('saves an assertion ID once and gives a request ID to one consumer', async () => {
      const provider = samlCacheProvider(cache);
      const until = Date.now() + 60_000;
      expect(await provider.saveIfAbsentAsync('a1', 'x', until)).to.equal(true);
      expect(await provider.saveIfAbsentAsync('a1', 'x', until)).to.equal(
        false,
      );
      await provider.saveAsync('_req', 'instant');
      expect(await provider.getAsync('_req')).to.equal('instant');
      const taken = await Promise.all([
        provider.consumeAsync('_req'),
        provider.consumeAsync('_req'),
      ]);
      expect(taken.filter((v) => v !== null)).to.deep.equal(['instant']);
      expect(await provider.removeAsync(null)).to.equal(null);
    });
  });

  it('decodes base64 text with non-ASCII characters', () => {
    expect(
      controller.b64DecodeUnicode(
        Buffer.from('Zoë', 'utf8').toString('base64'),
      ),
    ).to.equal('Zoë');
  });
});
