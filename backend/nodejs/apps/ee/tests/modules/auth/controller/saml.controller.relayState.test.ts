// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import passport from 'passport';
import { SamlController } from '../../../../../src/ee/modules/auth/controller/saml.controller';
import { AuthMethodType } from '../../../../../src/modules/auth/types/auth-method';
import { ConfigurationManagerServiceCommand } from '../../../../../src/libs/commands/configuration_manager/cm.service.command';
import { setOrgRepository } from '../../../../../src/libs/repositories/org';
import { setOrgAuthConfigRepository } from '../../../../../src/libs/repositories/org-auth-config';

const ORG = '64b000000000000000000a01';
const CHALLENGE = 'E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM';

describe('ee/auth/SamlController.signInViaSAML RelayState', () => {
  let controller: SamlController;

  beforeEach(async () => {
    const logger: any = { info() {}, warn() {}, error() {}, debug() {} };
    const config: any = {
      cmBackend: 'http://cm',
      scopedJwtSecret: 'secret',
      authBackend: 'http://auth',
      frontendUrl: 'http://fe',
      samlIssuer: 'pipeshub',
    };
    const sessionService: any = { getSession: async () => ({ orgId: ORG }) };
    controller = new SamlController(config, logger, sessionService);

    const samlConfig = {
      _id: 'cfg',
      orgId: ORG,
      isDeleted: false,
      authSteps: [
        { order: 1, allowedMethods: [{ type: AuthMethodType.SAML_SSO }] },
      ],
    };
    setOrgRepository({ getFirstLive: async () => ({ _id: ORG }) } as any);
    setOrgAuthConfigRepository({ getLive: async () => samlConfig } as any);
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
    sinon.stub(passport, 'use');
    await controller.updateSamlStrategiesWithCallback();
    sinon.stub(passport, 'authenticate').returns(sinon.stub() as any);
  });

  afterEach(() => {
    sinon.restore();
    setOrgRepository();
    setOrgAuthConfigRepository();
  });

  const relayStateFor = async (query: Record<string, string>) => {
    const req: any = {
      query: { sessionToken: 'sess', ...query },
      body: {},
      headers: {},
    };
    const next = sinon.stub();
    await controller.signInViaSAML(req, {} as any, next);
    expect(next.called, String(next.firstCall?.args[0])).to.equal(false);
    return JSON.parse(
      Buffer.from(req.query.RelayState, 'base64').toString('utf8'),
    );
  };

  it('carries the challenge for a web sign-in', async () => {
    expect(
      await relayStateFor({ client: 'web', code_challenge: CHALLENGE }),
    ).to.deep.equal({
      orgId: ORG,
      sessionToken: 'sess',
      spInitiated: true,
      client: 'web',
      codeChallenge: CHALLENGE,
    });
  });

  it('carries state and challenge for a desktop sign-in', async () => {
    expect(
      await relayStateFor({
        client: 'desktop',
        state: 'phd.abc',
        code_challenge: CHALLENGE,
      }),
    ).to.deep.equal({
      orgId: ORG,
      sessionToken: 'sess',
      spInitiated: true,
      client: 'desktop',
      state: 'phd.abc',
      codeChallenge: CHALLENGE,
    });
  });

  it('marks a plain start as SP-initiated so the callback cannot treat it as IdP-initiated', async () => {
    expect(await relayStateFor({})).to.deep.equal({
      orgId: ORG,
      sessionToken: 'sess',
      spInitiated: true,
    });
  });

  it('keeps a claimed client with a malformed challenge so the callback can refuse it', async () => {
    expect(
      await relayStateFor({ client: 'web', code_challenge: 'short' }),
    ).to.deep.equal({
      orgId: ORG,
      sessionToken: 'sess',
      spInitiated: true,
      client: 'web',
    });
  });
});
