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

// Unique to this file: the controller keeps loaded IdP configs in module state.
const LOADED = '64b000000000000000005a01';
const FETCH_FAILS = '64b000000000000000005a03';
const INCOMPLETE = '64b000000000000000005a04';
const THROWS = '64b000000000000000005a05';
const CHALLENGE = 'E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM';

const relay = (value: unknown) =>
  Buffer.from(JSON.stringify(value)).toString('base64');
const samlPolicy = (
  orgId: string,
  authSteps: unknown = [
    { order: 1, allowedMethods: [{ type: AuthMethodType.SAML_SSO }] },
  ],
) => ({ _id: 'cfg', orgId, isDeleted: false, authSteps });

describe('ee/auth/SamlController strategy loading and sign-in refusals', () => {
  let controller: SamlController;
  let logger: {
    info: sinon.SinonStub;
    warn: sinon.SinonStub;
    error: sinon.SinonStub;
    debug: sinon.SinonStub;
  };
  let session: { getSession: sinon.SinonStub };
  let passportUse: sinon.SinonStub;
  let execute: sinon.SinonStub;
  let installOrg: string | null;
  let policy: (orgId: string) => unknown;

  beforeEach(() => {
    logger = {
      info: sinon.stub(),
      warn: sinon.stub(),
      error: sinon.stub(),
      debug: sinon.stub(),
    };
    session = { getSession: sinon.stub().resolves({ orgId: LOADED }) };
    controller = new SamlController(
      {
        cmBackend: 'http://cm',
        scopedJwtSecret: 'secret',
        authBackend: 'http://auth',
        frontendUrl: 'http://fe',
        samlIssuer: 'pipeshub',
      } as never,
      logger as never,
      session as never,
    );
    installOrg = LOADED;
    policy = (orgId) => samlPolicy(orgId);
    setOrgRepository({
      getFirstLive: async () => (installOrg ? { _id: installOrg } : null),
    } as never);
    setOrgAuthConfigRepository({
      getLive: async (orgId: string) => policy(orgId),
    } as never);
    execute = sinon
      .stub(ConfigurationManagerServiceCommand.prototype, 'execute')
      .resolves({
        statusCode: 200,
        data: {
          certificate: 'cert',
          entryPoint: 'https://idp',
          emailKey: 'upn',
        },
      } as never);
    passportUse = sinon.stub(passport, 'use');
  });

  afterEach(() => {
    sinon.restore();
    setOrgRepository();
    setOrgAuthConfigRepository();
  });

  async function loadStrategy(): Promise<any> {
    installOrg = LOADED;
    await controller.updateSamlStrategiesWithCallback();
    expect(passportUse.calledOnce).to.equal(true);
    return passportUse.firstCall.args[0];
  }

  it('registers nothing before the install has an organisation', async () => {
    installOrg = null;
    await controller.updateSamlStrategiesWithCallback();
    expect(passportUse.called).to.equal(false);
    expect(execute.called).to.equal(false);
  });

  it('registers nothing for a config that failed to load or is incomplete, and keeps the default email key', async () => {
    const answers: Array<[string, () => void, string]> = [
      [
        FETCH_FAILS,
        () => execute.resolves({ statusCode: 500, data: {} }),
        `SAML config fetch failed for org ${FETCH_FAILS}`,
      ],
      [
        INCOMPLETE,
        () =>
          execute.resolves({
            statusCode: 200,
            data: { certificate: 'cert', entryPoint: '' },
          }),
        '',
      ],
      [
        THROWS,
        () => execute.rejects(new Error('cm down')),
        `SAML config load failed for org ${THROWS}`,
      ],
    ];
    for (const [orgId, answer, warning] of answers) {
      installOrg = orgId;
      answer();
      await controller.updateSamlStrategiesWithCallback();
      expect(passportUse.called, orgId).to.equal(false);
      expect(controller.getSamlEmailKeyByOrgId(orgId), orgId).to.equal('email');
      if (warning) {
        expect(
          logger.warn.args.some((args) => String(args[0]).includes(warning)),
          warning,
        ).to.equal(true);
      }
    }
  });

  it('loads a complete IdP config even before the policy allows SAML, so turning it on needs no reload', async () => {
    policy = (orgId) =>
      samlPolicy(orgId, [{ order: 1, allowedMethods: [{ type: 'password' }] }]);
    await loadStrategy();
    expect(controller.getSamlEmailKeyByOrgId(LOADED)).to.equal('upn');
  });

  describe('the registered strategy', () => {
    const options = (strategy: any, req: unknown) =>
      new Promise<{ err: Error | null; opts?: any }>((resolve) =>
        strategy._options.getSamlOptions(
          req,
          (err: Error | null, opts?: unknown) => resolve({ err, opts }),
        ),
      );

    it('refuses a request whose RelayState names no org', async () => {
      const strategy = await loadStrategy();
      const { err } = await options(strategy, { body: {}, query: {} });
      expect(err?.message).to.equal('Missing orgId in SAML RelayState');
    });

    it('refuses an org whose IdP config did not load', async () => {
      const strategy = await loadStrategy();
      const { err } = await options(strategy, {
        body: { RelayState: relay({ orgId: INCOMPLETE }) },
        query: {},
      });
      expect(err?.message).to.equal(
        `SAML is not configured for organization ${INCOMPLETE}`,
      );
    });

    it('uses the IdP of the org in the RelayState', async () => {
      const strategy = await loadStrategy();
      const { err, opts } = await options(strategy, {
        body: {},
        query: { RelayState: relay({ orgId: LOADED }) },
      });
      expect(err).to.equal(null);
      expect(opts).to.include({
        entryPoint: 'https://idp',
        idpCert: 'cert',
        issuer: 'pipeshub',
        wantAuthnResponseSigned: false,
        identifierFormat: null,
        disableRequestedAuthnContext: true,
      });
      expect(strategy._options.passReqToCallback).to.equal(true);
      expect(opts.callbackUrl).to.equal(
        'http://auth/api/v1/saml/signIn/callback',
      );
    });

    it('reports a request it cannot read as an error instead of throwing', async () => {
      const strategy = await loadStrategy();
      const { err } = await options(strategy, null);
      expect(err).to.be.instanceOf(TypeError);
    });

    it('tags the verified profile with the org and session from the RelayState', async () => {
      const strategy = await loadStrategy();
      const done = sinon.stub();
      const profile: Record<string, unknown> = { nameID: 'ada@example.com' };
      await strategy._signonVerify(
        {
          body: { RelayState: relay({ orgId: LOADED, sessionToken: 'sess' }) },
        },
        profile,
        done,
      );
      expect(done.firstCall.args).to.deep.equal([
        null,
        { nameID: 'ada@example.com', orgId: LOADED, sessionToken: 'sess' },
      ]);

      const failed = sinon.stub();
      await strategy._signonVerify(null, {}, failed);
      expect(failed.firstCall.args[0]).to.be.instanceOf(TypeError);
    });

    it('refuses every IdP logout request', async () => {
      const strategy = await loadStrategy();
      const done = sinon.stub();
      strategy._logoutVerify({}, {}, done);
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
      policy = () => null;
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
        policy = (orgId) => ({ ...samlPolicy(orgId), authSteps });
        const { error } = await signIn({ sessionToken: 'sess' });
        expect(error, JSON.stringify(authSteps)).to.be.instanceOf(
          ForbiddenError,
        );
      }
    });

    it('refuses an org that allows SAML but whose IdP config is not loaded', async () => {
      session.getSession.resolves({ orgId: INCOMPLETE });
      const { error, req } = await signIn({ sessionToken: 'sess' });
      expect(error).to.be.instanceOf(InternalServerError);
      expect(req.query.RelayState).to.equal(undefined);
    });

    it('drops a malformed desktop state and challenge but keeps the claimed client', async () => {
      await loadStrategy();
      sinon.stub(passport, 'authenticate').returns(sinon.stub() as never);
      const { error, req } = await signIn({
        sessionToken: 'sess',
        client: 'desktop',
        state: 'bad state!',
        code_challenge: 'short',
      });
      expect(error).to.equal(undefined);
      expect(
        JSON.parse(
          Buffer.from(req.query.RelayState, 'base64').toString('utf8'),
        ),
      ).to.deep.equal({
        orgId: LOADED,
        sessionToken: 'sess',
        spInitiated: true,
        client: 'desktop',
      });
    });

    it('ignores a client value other than web or desktop, along with its challenge', async () => {
      await loadStrategy();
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
      ).to.deep.equal({
        orgId: LOADED,
        sessionToken: 'sess',
        spInitiated: true,
      });
    });
  });

  describe('RelayState and email helpers', () => {
    it('prefers the posted RelayState and reads an unparsable one as empty', () => {
      expect(
        controller.parseRelayState({
          body: { RelayState: relay({ orgId: 'a' }) },
          query: { RelayState: relay({ orgId: 'b' }) },
        } as never),
      ).to.deep.equal({ orgId: 'a' });
      expect(controller.parseRelayState({ query: {} } as never)).to.deep.equal(
        {},
      );
      expect(
        controller.parseRelayState({
          body: { RelayState: 'not-json' },
        } as never),
      ).to.deep.equal({});
      expect(logger.warn.lastCall.args[0]).to.equal(
        'Failed to parse RelayState',
      );
    });

    it('takes the configured email attribute first, then the known fallbacks, and never an invalid email', () => {
      controller.updateOrgIdToSamlEmailKey('org-email-key', 'workEmail');
      expect(
        controller.getSamlEmail(
          { workEmail: 'ada@example.com', email: 'other@example.com' },
          'org-email-key',
        ),
      ).to.equal('ada@example.com');
      expect(
        controller.getSamlEmail(
          { workEmail: 'not-an-email', mail: 'mail@example.com' },
          'org-email-key',
        ),
      ).to.equal('mail@example.com');
      expect(
        controller.getSamlEmail(
          { nameID: 'id@example.com' },
          'org-without-key',
        ),
      ).to.equal('id@example.com');
      expect(
        controller.getSamlEmail(
          { email: 'nope', nameID: 'still nope' },
          'org-without-key',
        ),
      ).to.equal(null);
    });

    it('decodes base64 text with non-ASCII characters', () => {
      expect(
        controller.b64DecodeUnicode(
          Buffer.from('Zoë', 'utf8').toString('base64'),
        ),
      ).to.equal('Zoë');
    });
  });
});
