// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import jwt from 'jsonwebtoken';
import passport from 'passport';
import { Container } from 'inversify';
import { createSamlRouter } from '../../../../../src/ee/modules/auth/routes/saml.routes';
import { SAML_LOGOUT_UNSUPPORTED_MESSAGE } from '../../../../../src/ee/modules/auth/controller/saml.controller';
import { Logger } from '../../../../../src/libs/services/logger.service';
import { setUserRepository } from '../../../../../src/libs/repositories/user';
import { setOrgRepository } from '../../../../../src/libs/repositories/org';
import { setOrgAuthConfigRepository } from '../../../../../src/libs/repositories/org-auth-config';
import { setSessionFamilyRepository } from '../../../../../src/libs/repositories/session-family';

const ORG = '64b000000000000000000a01';
const MEMBER_ID = '64c0000000000000000000a1';
const JIT_ID = '64c0000000000000000000ff';
const JWT_SECRET = 'jwt-secret';
const CHALLENGE = 'a'.repeat(43);
const DESKTOP_STATE = 'phd.desk-1';

describe('ee/auth/saml.routes POST /signIn/callback refusals and multi-step sign-in', () => {
  let container: Container;
  let relayState: Record<string, unknown>;
  let member: Record<string, unknown> | null;
  let authSteps: unknown;
  let sessionService: {
    getSession: sinon.SinonStub;
    createSession: sinon.SinonStub;
    completeAuthentication: sinon.SinonStub;
  };
  let jitService: { provisionUser: sinon.SinonStub };
  let cmService: { getConfig: sinon.SinonStub };
  let handoff: { issue: sinon.SinonStub; redeem: sinon.SinonStub };
  let samlController: {
    parseRelayState: () => unknown;
    getSamlEmail: sinon.SinonStub;
    signInViaSAML: sinon.SinonStub;
  };

  beforeEach(() => {
    relayState = { orgId: ORG };
    member = {
      _id: MEMBER_ID,
      email: 'ada@orga.com',
      orgId: ORG,
      fullName: 'Ada',
      role: 'member',
      hasLoggedIn: true,
    };
    authSteps = [{ allowedMethods: [{ type: 'samlSso' }] }];

    setUserRepository({
      getLiveByEmail: async (orgId: string, email: string) =>
        member && member.email === email && member.orgId === orgId
          ? member
          : null,
      getAccountState: async () => ({ kind: 'human', isDisabled: false }),
    } as never);
    setOrgRepository({
      getLive: async (id: string) => ({ _id: id, accountType: 'business' }),
    } as never);
    setOrgAuthConfigRepository({
      getLive: async () =>
        authSteps === null ? null : { _id: 'cfg', orgId: ORG, authSteps },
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
        .callsFake(async (email: string, _d: unknown, orgId: string) => ({
          _id: JIT_ID,
          email,
          orgId,
          fullName: 'Jit',
          role: 'member',
        })),
    };
    cmService = {
      getConfig: sinon
        .stub()
        .resolves({ statusCode: 200, data: { enableJit: false } }),
    };
    handoff = {
      issue: sinon.stub().resolves('one-time-code'),
      redeem: sinon.stub(),
    };
    samlController = {
      parseRelayState: () => relayState,
      getSamlEmail: sinon
        .stub()
        .callsFake((profile: any) => profile.email ?? null),
      signInViaSAML: sinon.stub().resolves(),
    };

    container = new Container();
    container.bind<any>('AppConfig').toConstantValue({
      frontendUrl: 'http://frontend',
      jwtSecret: JWT_SECRET,
      scopedJwtSecret: 'scoped-secret',
      cmBackend: 'http://cm',
    });
    container
      .bind<any>('IamService')
      .toConstantValue({ updateUser: sinon.stub().resolves() });
    container.bind<any>('SessionService').toConstantValue(sessionService);
    container.bind<any>('SamlController').toConstantValue(samlController);
    container.bind<any>('JitProvisioningService').toConstantValue(jitService);
    container
      .bind<any>('ConfigurationManagerService')
      .toConstantValue(cmService);
    container.bind<any>('SamlDesktopHandoffService').toConstantValue(handoff);
    container
      .bind<any>('Logger')
      .toConstantValue({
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

  function route(path: string) {
    const router: any = createSamlRouter(container);
    const layer = router.stack.find(
      (l: any) => l.route?.path === path && l.route.methods.post,
    );
    return layer.route.stack[layer.route.stack.length - 1].handle;
  }

  async function callback(
    user: Record<string, unknown> | null = { email: 'ada@orga.com' },
  ) {
    const res: any = { redirect: sinon.stub().returnsThis() };
    await route('/signIn/callback')(
      { user, body: {}, query: {}, headers: {} },
      res,
      sinon.stub(),
    );
    const issued = handoff.issue.firstCall?.args[0] as
      { accessToken: string } | undefined;
    return {
      redirect: res.redirect.firstCall?.args[0] as string,
      token: issued
        ? (jwt.verify(issued.accessToken, JWT_SECRET) as {
            orgId: string;
            userId: string;
          })
        : null,
    };
  }

  it('sends a callback without a SAML profile to the login page', async () => {
    const { redirect, token } = await callback(null);
    expect(redirect).to.equal('http://frontend/login?saml_error=unknown');
    expect(token).to.equal(null);
  });

  it('takes the org from the profile when the RelayState has none', async () => {
    relayState = {};
    const { token } = await callback({ email: 'ada@orga.com', orgId: ORG });
    expect(token).to.include({ orgId: ORG, userId: MEMBER_ID });
  });

  it('refuses a callback with no org in the RelayState or the profile', async () => {
    relayState = {};
    const { redirect } = await callback();
    expect(redirect).to.equal(
      'http://frontend/login?saml_error=missing_org_context',
    );
    expect(cmService.getConfig.called).to.equal(false);
  });

  it('makes a claimed web or desktop sign-in without a valid challenge restart', async () => {
    for (const client of ['web', 'desktop']) {
      handoff.issue.resetHistory();
      relayState = {
        orgId: ORG,
        client,
        state: DESKTOP_STATE,
        codeChallenge: 'short',
      };
      const { redirect } = await callback();
      expect(redirect, client).to.include('saml_error=sign_in_restart');
      expect(handoff.issue.called, client).to.equal(false);
    }
  });

  it('refuses an org without an auth config or without SAML in its steps', async () => {
    for (const steps of [
      null,
      undefined,
      [{}],
      [{ allowedMethods: [{ type: 'password' }] }],
    ]) {
      authSteps = steps;
      const { redirect } = await callback();
      expect(redirect, JSON.stringify(steps)).to.equal(
        'http://frontend/login?saml_error=saml_sso_disabled',
      );
    }
    expect(handoff.issue.called).to.equal(false);
  });

  it('reports a desktop sign-in error through the success page, keeping its state', async () => {
    relayState = {
      orgId: ORG,
      client: 'desktop',
      state: DESKTOP_STATE,
      codeChallenge: CHALLENGE,
    };
    authSteps = [];
    const { redirect } = await callback();
    expect(redirect).to.equal(
      `http://frontend/auth/sign-in/samlSso/success?state=${DESKTOP_STATE}&saml_error=saml_sso_disabled`,
    );
  });

  it('hands a desktop sign-in a code bound to its challenge, with its state', async () => {
    relayState = {
      orgId: ORG,
      client: 'desktop',
      state: DESKTOP_STATE,
      codeChallenge: CHALLENGE,
    };
    const { redirect, token } = await callback();
    expect(token).to.include({ orgId: ORG, userId: MEMBER_ID });
    expect(handoff.issue.firstCall.args[1]).to.equal(CHALLENGE);
    expect(redirect).to.equal(
      `http://frontend/auth/sign-in/samlSso/success?state=${DESKTOP_STATE}&code=one-time-code`,
    );
  });

  it('refuses an assertion without a valid email', async () => {
    samlController.getSamlEmail.returns(null);
    const { redirect } = await callback();
    expect(redirect).to.equal('http://frontend/login?saml_error=unknown');
    expect(handoff.issue.called).to.equal(false);
  });

  it('reports a non-Error failure as unknown', async () => {
    samlController.getSamlEmail.callsFake(() => {
      throw 'not an Error';
    });
    const { redirect } = await callback();
    expect(redirect).to.equal('http://frontend/login?saml_error=unknown');
  });

  it('refuses a first sign-in for an unknown email when the SSO config cannot be read', async () => {
    member = null;
    cmService.getConfig.resolves({ statusCode: 500 });
    const { redirect } = await callback();
    expect(redirect).to.equal('http://frontend/login?saml_error=jit_disabled');
    expect(jitService.provisionUser.called).to.equal(false);
  });

  describe('with a sign-in session from an earlier step', () => {
    it('finishes the session it was started with, without creating another', async () => {
      relayState = { orgId: ORG, sessionToken: 'sess' };
      sessionService.getSession.resolves({
        orgId: ORG,
        userId: MEMBER_ID,
        currentStep: 0,
      });
      const { token } = await callback();
      expect(token).to.include({ orgId: ORG, userId: MEMBER_ID });
      expect(sessionService.createSession.called).to.equal(false);
      expect(
        sessionService.completeAuthentication.firstCall.args[0],
      ).to.include({ userId: MEMBER_ID });
    });

    it('refuses a SAML account other than the one an earlier step proved', async () => {
      relayState = { orgId: ORG, sessionToken: 'sess' };
      sessionService.getSession.resolves({
        orgId: ORG,
        userId: 'someone-else',
        currentStep: 1,
      });
      const { redirect, token } = await callback();
      expect(redirect).to.equal(
        'http://frontend/login?saml_error=account_changed',
      );
      expect(token).to.equal(null);
      expect(sessionService.completeAuthentication.called).to.equal(false);
    });

    it('refuses a later step when SAML proves no account at all', async () => {
      member = null;
      relayState = { orgId: ORG, sessionToken: 'sess' };
      sessionService.getSession.resolves({
        orgId: ORG,
        userId: MEMBER_ID,
        currentStep: 1,
      });
      const { redirect } = await callback();
      expect(redirect).to.equal(
        'http://frontend/login?saml_error=account_changed',
      );
      expect(jitService.provisionUser.called).to.equal(false);
    });

    it('accepts the same account on a later step', async () => {
      relayState = { orgId: ORG, sessionToken: 'sess' };
      sessionService.getSession.resolves({
        orgId: ORG,
        userId: MEMBER_ID,
        currentStep: 1,
      });
      const { token } = await callback();
      expect(token).to.include({ userId: MEMBER_ID });
    });

    it('refuses a session that names no known account for an email it cannot find', async () => {
      member = null;
      relayState = { orgId: ORG, sessionToken: 'sess' };
      sessionService.getSession.resolves({
        orgId: ORG,
        userId: MEMBER_ID,
        currentStep: 0,
      });
      const { redirect } = await callback();
      expect(redirect).to.equal('http://frontend/login?saml_error=unknown');
      expect(sessionService.completeAuthentication.called).to.equal(false);
    });

    it('provisions an account the session marked as not found, only when SAML JIT is on for it', async () => {
      member = null;
      relayState = { orgId: ORG, sessionToken: 'sess' };
      sessionService.getSession.resolves({
        orgId: ORG,
        userId: 'NOT_FOUND',
        currentStep: 0,
        jitConfig: { saml: false },
      });
      expect((await callback()).redirect).to.equal(
        'http://frontend/login?saml_error=jit_disabled',
      );
      sessionService.getSession.resolves({
        orgId: ORG,
        userId: 'NOT_FOUND',
        currentStep: 0,
      });
      expect((await callback()).redirect).to.equal(
        'http://frontend/login?saml_error=jit_disabled',
      );
      expect(jitService.provisionUser.called).to.equal(false);

      sessionService.getSession.resolves({
        orgId: ORG,
        userId: 'NOT_FOUND',
        currentStep: 0,
        jitConfig: { saml: true },
      });
      const { token } = await callback();
      expect(jitService.provisionUser.firstCall.args[2]).to.equal(ORG);
      expect(token).to.include({ orgId: ORG, userId: JIT_ID });
    });
  });

  describe('passport stage of the callback', () => {
    function passportStage() {
      const router: any = createSamlRouter(container);
      const layer = router.stack.find(
        (l: any) =>
          l.route?.path === '/signIn/callback' && l.route.methods.post,
      );
      return layer.route.stack[0].handle;
    }

    function run(req: Record<string, unknown>, headersSent = false) {
      const res: any = { headersSent, redirect: sinon.stub().returnsThis() };
      const next = sinon.stub();
      passportStage()({ body: {}, query: {}, headers: {}, ...req }, res, next);
      return {
        res,
        next,
        redirect: res.redirect.firstCall?.args[0] as string | undefined,
      };
    }

    it('refuses an IdP logout request posted or sent to the sign-in callback, without running passport', () => {
      const authenticate = sinon.stub(passport, 'authenticate');
      for (const req of [
        { body: { SAMLRequest: 'x' } },
        { query: { SAMLRequest: '' } },
      ]) {
        const { redirect, next } = run(req);
        expect(redirect).to.equal(
          `http://frontend/login?saml_error=${encodeURIComponent(SAML_LOGOUT_UNSUPPORTED_MESSAGE)}`,
        );
        expect(next.called).to.equal(false);
      }
      expect(authenticate.called).to.equal(false);
    });

    it('continues to the token stage after passport accepts the assertion', () => {
      const authenticate = sinon
        .stub(passport, 'authenticate')
        .returns(((_req: any, _res: any, next: any) => next()) as never);
      const { next, res } = run({ body: undefined });
      expect(next.calledOnce).to.equal(true);
      expect(res.redirect.called).to.equal(false);
      expect(authenticate.firstCall.args[1]).to.deep.equal({
        session: false,
        failureRedirect: 'http://frontend/login?saml_error=auth_failed',
      });
    });

    it('sends a desktop sign-in failure back through the success page', () => {
      relayState = {
        orgId: ORG,
        client: 'desktop',
        state: DESKTOP_STATE,
        codeChallenge: CHALLENGE,
      };
      const authenticate = sinon
        .stub(passport, 'authenticate')
        .returns(((_req: any, _res: any, next: any) =>
          next(new Error('Invalid signature'))) as never);
      const { redirect, next } = run({});
      expect(authenticate.firstCall.args[1].failureRedirect).to.equal(
        `http://frontend/auth/sign-in/samlSso/success?state=${DESKTOP_STATE}&saml_error=auth_failed`,
      );
      expect(redirect).to.equal(
        `http://frontend/auth/sign-in/samlSso/success?state=${DESKTOP_STATE}&saml_error=Invalid+signature`,
      );
      expect(next.called).to.equal(false);
    });

    it('redirects a passport error, with or without a message, to the login page', () => {
      const failures: unknown[] = ['bad response', { message: '' }];
      sinon
        .stub(passport, 'authenticate')
        .callsFake(
          (() => (_req: any, _res: any, next: any) =>
            next(failures.shift())) as never,
        );
      expect(run({}).redirect).to.equal(
        'http://frontend/login?saml_error=bad%20response',
      );
      expect(run({}).redirect).to.equal(
        'http://frontend/login?saml_error=%5Bobject%20Object%5D',
      );
    });

    it('does nothing more once passport has already answered, error or not', () => {
      const outcomes: unknown[] = [new Error('late'), undefined];
      sinon
        .stub(passport, 'authenticate')
        .callsFake(
          (() => (_req: any, _res: any, next: any) =>
            next(outcomes.shift())) as never,
        );
      for (let i = 0; i < 2; i += 1) {
        const { res, next } = run({}, true);
        expect(res.redirect.called).to.equal(false);
        expect(next.called).to.equal(false);
      }
    });

    it('treats a throwing passport setup as a failed sign-in, whatever it throws', () => {
      const authenticate = sinon
        .stub(passport, 'authenticate')
        .throws(new Error('Unknown authentication strategy "saml"'));
      expect(run({}).redirect).to.equal(
        'http://frontend/login?saml_error=auth_failed',
      );
      authenticate.callsFake(() => {
        throw 'no strategy';
      });
      expect(run({}).redirect).to.equal(
        'http://frontend/login?saml_error=auth_failed',
      );
    });
  });

  describe('GET /signIn', () => {
    it('hands the request to the controller and passes its failure on', async () => {
      const router: any = createSamlRouter(container);
      const handler = router.stack.find((l: any) => l.route?.path === '/signIn')
        .route.stack[0].handle;
      const failure = new Error('session expired');
      samlController.signInViaSAML.rejects(failure);
      const next = sinon.stub();
      const req = { query: { sessionToken: 's' } };
      await handler(req, {}, next);
      expect(samlController.signInViaSAML.firstCall.args[0]).to.equal(req);
      expect(next.firstCall.args[0]).to.equal(failure);
    });
  });

  describe('code exchange', () => {
    for (const path of ['/exchange', '/desktop/exchange']) {
      it(`${path} returns the tokens for a redeemed code and passes a refusal on`, async () => {
        handoff.redeem.resolves({ accessToken: 'a', refreshToken: 'r' });
        const json = sinon.stub();
        const res: any = { status: sinon.stub().returns({ json }) };
        const next = sinon.stub();
        await route(path)(
          { body: { code: 'c', codeVerifier: 'v' } },
          res,
          next,
        );
        expect(handoff.redeem.firstCall.args).to.deep.equal(['c', 'v']);
        expect(res.status.firstCall.args[0]).to.equal(200);
        expect(json.firstCall.args[0]).to.deep.equal({
          accessToken: 'a',
          refreshToken: 'r',
        });

        const refusal = new Error('code already used');
        handoff.redeem.rejects(refusal);
        await route(path)({ body: { code: 'c' } }, res, next);
        expect(next.firstCall.args[0]).to.equal(refusal);
      });
    }
  });

  describe('audit lines', () => {
    const auditLines = (stub: sinon.SinonStub) =>
      stub
        .getCalls()
        .map((call) => ({
          event: call.args[0] as string,
          ...(call.args[1] as object),
        }));

    it('writes one line for a refusal and one for a sign-in, without the email', async () => {
      const auditInfo = sinon.stub(
        Logger.getInstance({ service: 'audit' }),
        'info',
      );
      member = null;

      await callback({ email: 'new@orga.com' });

      expect(auditLines(auditInfo)).to.deep.equal([
        {
          event: 'auth.sign_in',
          org_id: ORG,
          actor: null,
          target: null,
          outcome: 'failure',
          reason: 'no_account',
          auth_method: 'samlSso',
          event_name: 'auth.sign_in',
        },
      ]);

      auditInfo.resetHistory();
      member = {
        _id: MEMBER_ID,
        email: 'ada@orga.com',
        orgId: ORG,
        fullName: 'Ada',
        role: 'member',
        hasLoggedIn: true,
      };
      await callback();

      const [line] = auditLines(auditInfo);
      expect(auditLines(auditInfo)).to.have.length(1);
      expect(line).to.include({
        event: 'auth.sign_in',
        outcome: 'success',
        org_id: ORG,
        auth_method: 'samlSso',
      });
      expect(JSON.stringify(auditLines(auditInfo))).to.not.include('orga.com');
    });

    it('keeps the real reason when the unsigned RelayState org is not a well-formed id', async () => {
      const auditInfo = sinon.stub(
        Logger.getInstance({ service: 'audit' }),
        'info',
      );
      member = null;

      relayState = { orgId: 'not-an-id@evil.test' };
      await callback({ email: 'new@orga.com' });
      let [line] = auditLines(auditInfo);
      expect(auditLines(auditInfo)).to.have.length(1);
      expect(line).to.include({
        event: 'auth.sign_in',
        outcome: 'failure',
        reason: 'no_account',
      });
      expect(line).to.not.have.property('org_id');

      auditInfo.resetHistory();
      relayState = { orgId: ORG.toUpperCase() };
      await callback({ email: 'new@orga.com' });
      [line] = auditLines(auditInfo);
      expect(line).to.include({
        outcome: 'failure',
        reason: 'no_account',
        org_id: ORG,
      });
    });
  });
});
