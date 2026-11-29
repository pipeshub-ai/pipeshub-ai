// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import jwt from 'jsonwebtoken';
import { Container } from 'inversify';
import { createSamlRouter } from '../../../../../src/ee/modules/auth/routes/saml.routes';
import { setUserRepository } from '../../../../../src/libs/repositories/user';
import { setOrgRepository } from '../../../../../src/libs/repositories/org';
import { setOrgAuthConfigRepository } from '../../../../../src/libs/repositories/org-auth-config';
import { setSessionFamilyRepository } from '../../../../../src/libs/repositories/session-family';

const ORG_A = '64b000000000000000000a01';
const ORG_B = '64b000000000000000000b01';
const JWT_SECRET = 'jwt-secret';

interface FakeUser {
  _id: string;
  email: string;
  orgId: string;
  fullName: string;
  role: string;
  hasLoggedIn?: boolean;
}

describe('ee/auth/saml.routes POST /signIn/callback — org scoping (AU-1)', () => {
  let container: Container;
  let users: FakeUser[];
  let relayState: Record<string, unknown>;
  let sessionService: any;
  let jitService: any;
  let cmService: any;
  let lookups: Array<[string, string]>;
  let handoffIssue: sinon.SinonStub;

  const victimInOrgB: FakeUser = {
    _id: '64c0000000000000000000b1',
    email: 'victim@orgb.com',
    orgId: ORG_B,
    fullName: 'Victim B',
    role: 'admin',
    hasLoggedIn: true,
  };

  beforeEach(() => {
    users = [victimInOrgB];
    relayState = { orgId: ORG_A };
    lookups = [];

    setUserRepository({
      getLiveByEmail: async (orgId: string, email: string) => {
        lookups.push([orgId, email]);
        return (
          users.find((u) => u.email === email && u.orgId === orgId) ?? null
        );
      },
      // generateAuthToken checks the account before issuing a session.
      getAccountState: async () => ({ kind: 'human', isDisabled: false }),
    } as never);
    setOrgRepository({
      getLive: async (id: string) => ({ _id: id, accountType: 'business' }),
    } as never);
    setOrgAuthConfigRepository({
      getLive: async (orgId: string) => ({
        _id: 'cfg',
        orgId,
        authSteps: [{ order: 1, allowedMethods: [{ type: 'samlSso' }] }],
      }),
    } as never);
    setSessionFamilyRepository({ start: async () => undefined } as never);

    sessionService = {
      getSession: sinon.stub().resolves(null),
      createSession: sinon
        .stub()
        .callsFake(async (s: any) => ({ ...s, token: 'new-session' })),
      completeAuthentication: sinon.stub().resolves(),
    };
    jitService = {
      provisionUser: sinon
        .stub()
        .callsFake(async (email: string, _d: any, orgId: string) => ({
          _id: '64c0000000000000000000ff',
          email,
          orgId,
          fullName: 'Jit User',
          role: 'member',
          hasLoggedIn: true,
        })),
    };
    cmService = {
      getConfig: sinon
        .stub()
        .resolves({ statusCode: 200, data: { enableJit: false } }),
    };

    container = new Container();
    container.bind<any>('AppConfig').toConstantValue({
      frontendUrl: 'http://frontend',
      jwtSecret: JWT_SECRET,
      scopedJwtSecret: 'scoped-secret',
      cmBackend: 'http://cm',
    });
    container.bind<any>('SessionService').toConstantValue(sessionService);
    container
      .bind<any>('IamService')
      .toConstantValue({ updateUser: sinon.stub().resolves() });
    container.bind<any>('SamlController').toConstantValue({
      parseRelayState: () => relayState,
      getSamlEmail: (profile: any) => profile.email,
    });
    container.bind<any>('JitProvisioningService').toConstantValue(jitService);
    container
      .bind<any>('ConfigurationManagerService')
      .toConstantValue(cmService);
    handoffIssue = sinon.stub().resolves('one-time-code');
    container.bind<any>('SamlDesktopHandoffService').toConstantValue({
      issue: handoffIssue,
      redeem: sinon.stub(),
    });
    container.bind<any>('Logger').toConstantValue({
      info: sinon.stub(),
      debug: sinon.stub(),
      warn: sinon.stub(),
      error: sinon.stub(),
    });
  });

  afterEach(() => {
    sinon.restore();
    setUserRepository();
    setOrgRepository();
    setOrgAuthConfigRepository();
    setSessionFamilyRepository();
  });

  /** Runs the post-passport handler with an assertion for `email`, as the RelayState org's IdP signed it. */
  async function callback(email: string) {
    const router: any = createSamlRouter(container);
    const layer = router.stack.find(
      (l: any) =>
        l.route && l.route.path === '/signIn/callback' && l.route.methods.post,
    );
    const handler = layer.route.stack[layer.route.stack.length - 1].handle;
    const res: any = {
      cookie: sinon.stub().returnsThis(),
      redirect: sinon.stub().returnsThis(),
    };
    await handler(
      { user: { email }, body: {}, query: {}, headers: {} },
      res,
      sinon.stub(),
    );
    // Tokens are never set as cookies; they go out only through the one-time handoff code.
    expect(res.cookie.called).to.equal(false);
    const issued = handoffIssue.firstCall?.args[0] as
      { accessToken: string; refreshToken: string } | undefined;
    return {
      redirect: res.redirect.firstCall?.args[0] as string | undefined,
      token: issued
        ? (jwt.verify(issued.accessToken, JWT_SECRET) as {
            orgId: string;
            userId: string;
          })
        : null,
      refresh: issued
        ? (jwt.decode(issued.refreshToken) as { userId: string; sid?: string })
        : null,
    };
  }

  it('does not return an org-B token for an org-B-only email asserted with RelayState org A', async () => {
    const { redirect, token } = await callback('victim@orgb.com');

    expect(token).to.equal(null);
    expect(redirect).to.include('saml_error=jit_disabled');
    expect(lookups[0]).to.deep.equal([ORG_A, 'victim@orgb.com']);
  });

  it('with JIT on, provisions that email into org A instead of signing into org B', async () => {
    cmService.getConfig.resolves({
      statusCode: 200,
      data: { enableJit: true },
    });

    const { token } = await callback('victim@orgb.com');

    expect(jitService.provisionUser.firstCall.args[2]).to.equal(ORG_A);
    expect(jitService.provisionUser.firstCall.args[3]).to.equal('saml');
    expect(token?.orgId).to.equal(ORG_A);
    expect(token?.userId).to.not.equal(victimInOrgB._id);
  });

  it('picks the org-A account when the email exists in both orgs, with a refresh token of a new session', async () => {
    users.push({
      ...victimInOrgB,
      _id: '64c0000000000000000000a1',
      orgId: ORG_A,
      role: 'member',
    });

    const { token, refresh } = await callback('victim@orgb.com');

    expect(token?.orgId).to.equal(ORG_A);
    expect(token?.userId).to.equal('64c0000000000000000000a1');
    expect(refresh?.userId).to.equal('64c0000000000000000000a1');
    expect(refresh?.sid).to.be.a('string');
  });

  it('matches the member regardless of the email case the IdP sends', async () => {
    users.push({
      ...victimInOrgB,
      _id: '64c0000000000000000000a1',
      email: 'alice@orga.com',
      orgId: ORG_A,
    });

    const { token } = await callback('Alice@OrgA.com');

    expect(token?.userId).to.equal('64c0000000000000000000a1');
  });

  it('refuses a session that was started for a different org than the RelayState', async () => {
    relayState = { orgId: ORG_A, sessionToken: 'org-b-session' };
    sessionService.getSession.resolves({
      orgId: ORG_B,
      userId: victimInOrgB._id,
      currentStep: 0,
    });

    const { redirect, token } = await callback('victim@orgb.com');

    expect(token).to.equal(null);
    expect(redirect).to.include('saml_error=auth_failed');
    expect(sessionService.completeAuthentication.called).to.equal(false);
  });

  it('refuses to mint a token if the resolved account is not in the RelayState org', async () => {
    cmService.getConfig.resolves({
      statusCode: 200,
      data: { enableJit: true },
    });
    jitService.provisionUser.resolves({ ...victimInOrgB });

    const { redirect, token } = await callback('victim@orgb.com');

    expect(token).to.equal(null);
    expect(redirect).to.include('saml_error=unknown');
  });

  describe('one-time code handoff (#4173)', () => {
    const CHALLENGE = 'a'.repeat(43);
    const member = () =>
      users.push({
        ...victimInOrgB,
        _id: '64c0000000000000000000a1',
        orgId: ORG_A,
        role: 'member',
      });

    it('binds a web sign-in code to its PKCE challenge', async () => {
      member();
      relayState = {
        orgId: ORG_A,
        spInitiated: true,
        client: 'web',
        codeChallenge: CHALLENGE,
      };

      const { redirect, token } = await callback('victim@orgb.com');

      expect(token?.orgId).to.equal(ORG_A);
      expect(handoffIssue.firstCall.args[1]).to.equal(CHALLENGE);
      expect(redirect).to.equal(
        'http://frontend/auth/sign-in/samlSso/success?code=one-time-code',
      );
    });

    it('makes an SP-initiated sign-in without a challenge restart instead of issuing a code', async () => {
      member();
      relayState = { orgId: ORG_A, spInitiated: true };

      const { redirect, token } = await callback('victim@orgb.com');

      expect(token).to.equal(null);
      expect(handoffIssue.called).to.equal(false);
      expect(redirect).to.include('saml_error=sign_in_restart');
    });

    it('issues an unbound code for an IdP-initiated sign-in', async () => {
      member();

      const { token } = await callback('victim@orgb.com');

      expect(token?.orgId).to.equal(ORG_A);
      expect(handoffIssue.firstCall.args[1]).to.equal(undefined);
    });
  });
});
