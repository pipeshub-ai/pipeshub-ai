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
  SAML_REQUEST_NAMESPACE,
} from '../../../../../src/ee/modules/auth/controller/saml.controller';
import { AuthMethodType } from '../../../../../src/modules/auth/types/auth-method';
import { ConfigurationManagerServiceCommand } from '../../../../../src/libs/commands/configuration_manager/cm.service.command';
import { BadRequestError } from '../../../../../src/libs/errors/http.errors';
import { setOrgRepository } from '../../../../../src/libs/repositories/org';
import { setOrgAuthConfigRepository } from '../../../../../src/libs/repositories/org-auth-config';
import { InProcessCacheService } from '../../../../../src/libs/services/redis.service';

const ORG = '64b000000000000000000a01';
const CHALLENGE = 'E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM';
const SAML_ONLY = [
  { order: 1, allowedMethods: [{ type: AuthMethodType.SAML_SSO }] },
];

describe('ee/auth/SamlController.signInViaSAML: what a started sign-in keeps', () => {
  let controller: SamlController;
  let cache: InProcessCacheService;
  let session: Record<string, unknown>;

  beforeEach(() => {
    const logger: any = { info() {}, warn() {}, error() {}, debug() {} };
    const config: any = {
      cmBackend: 'http://cm',
      scopedJwtSecret: 'secret',
      authBackend: 'http://auth',
      frontendUrl: 'http://fe',
      samlIssuer: 'pipeshub',
    };
    session = { orgId: ORG, authConfig: SAML_ONLY, currentStep: 0 };
    const sessionService: any = { getSession: async () => session };
    cache = new InProcessCacheService();
    controller = new SamlController(config, logger, sessionService, cache);

    setOrgRepository({ getFirstLive: async () => ({ _id: ORG }) } as any);
    setOrgAuthConfigRepository({
      getLive: async () => ({ _id: 'cfg', orgId: ORG, authSteps: SAML_ONLY }),
    } as any);
    sinon
      .stub(ConfigurationManagerServiceCommand.prototype, 'execute')
      .resolves({
        statusCode: 200,
        data: {
          certificate: 'cert',
          entryPoint: 'https://idp',
          emailKey: 'email',
        },
      } as any);
    sinon.stub(passport, 'authenticate').returns(sinon.stub() as any);
  });

  afterEach(() => {
    sinon.restore();
    setOrgRepository();
    setOrgAuthConfigRepository();
  });

  const start = async (query: Record<string, string>) => {
    const req: any = {
      query: { sessionToken: 'sess', ...query },
      body: {},
      headers: {},
    };
    const next = sinon.stub();
    await controller.signInViaSAML(req, {} as any, next);
    expect(next.called, String(next.firstCall?.args[0])).to.equal(false);
    const relayState = JSON.parse(
      Buffer.from(req.query.RelayState, 'base64').toString('utf8'),
    );
    const saved = await cache.get(req.samlRequestId, {
      namespace: SAML_REQUEST_NAMESPACE,
    });
    return { req, relayState, saved };
  };

  it('keeps the challenge of a web sign-in on the server, under the AuthnRequest ID, not in RelayState', async () => {
    const { req, relayState, saved } = await start({
      client: 'web',
      code_challenge: CHALLENGE,
    });
    expect(req.samlRequestId).to.match(/^_[0-9a-f]{40}$/);
    expect(saved).to.deep.equal({
      orgId: ORG,
      sessionToken: 'sess',
      client: 'web',
      codeChallenge: CHALLENGE,
    });
    expect(relayState).to.deep.equal({ client: 'web' });
  });

  it('keeps state and challenge of a desktop sign-in; RelayState carries the state only to report errors', async () => {
    const { relayState, saved } = await start({
      client: 'desktop',
      state: 'phd.abc',
      code_challenge: CHALLENGE,
    });
    expect(saved).to.deep.equal({
      orgId: ORG,
      sessionToken: 'sess',
      client: 'desktop',
      state: 'phd.abc',
      codeChallenge: CHALLENGE,
    });
    expect(relayState).to.deep.equal({ client: 'desktop', state: 'phd.abc' });
  });

  it('keeps the address typed on the sign-in page, which RelayState never carries', async () => {
    const { saved, relayState } = await start({
      client: 'web',
      code_challenge: CHALLENGE,
      email: ' Ada@OrgA.com ',
    });
    expect(saved).to.include({ email: 'Ada@OrgA.com' });
    expect(relayState).to.deep.equal({ client: 'web' });
    expect((await start({ email: ' ' })).saved).to.not.have.property('email');
  });

  it('records a plain start too, so the callback knows this server sent it', async () => {
    const { saved, relayState } = await start({});
    expect(saved).to.deep.equal({ orgId: ORG, sessionToken: 'sess' });
    expect(relayState).to.deep.equal({});
  });

  it('keeps a claimed client with a malformed challenge so the callback can refuse it', async () => {
    const { saved } = await start({ client: 'web', code_challenge: 'short' });
    expect(saved).to.deep.equal({
      orgId: ORG,
      sessionToken: 'sess',
      client: 'web',
    });
  });

  it('refuses to start SAML at a step of the session that does not allow it', async () => {
    session = {
      orgId: ORG,
      currentStep: 0,
      authConfig: [
        { order: 1, allowedMethods: [{ type: 'password' }] },
        { order: 2, allowedMethods: [{ type: AuthMethodType.SAML_SSO }] },
      ],
    };
    setOrgAuthConfigRepository({
      getLive: async () => ({
        _id: 'cfg',
        orgId: ORG,
        authSteps: session.authConfig,
      }),
    } as any);
    const req: any = { query: { sessionToken: 'sess' }, body: {}, headers: {} };
    const next = sinon.stub();
    await controller.signInViaSAML(req, {} as any, next);
    expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError);
    expect(req.samlRequestId).to.equal(undefined);
    expect((passport.authenticate as sinon.SinonStub).called).to.equal(false);
  });
});
