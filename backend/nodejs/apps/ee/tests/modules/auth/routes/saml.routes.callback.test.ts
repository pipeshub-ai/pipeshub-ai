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
import {
  createSamlRouter,
  SAML_ERROR_CODES,
  samlErrorCode,
} from '../../../../../src/ee/modules/auth/routes/saml.routes';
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
const step = (order: number, ...types: string[]) => ({
  order,
  allowedMethods: types.map((type) => ({ type })),
});
const SAML_ONLY = [step(1, 'samlSso')];

describe('ee/auth/saml.routes POST /signIn/callback refusals and multi-step sign-in', () => {
  let container: Container;
  let relayState: Record<string, unknown>;
  let member: Record<string, unknown> | null;
  let authSteps: unknown;
  let started: Map<string, Record<string, unknown>>;
  let accountState: sinon.SinonStub;
  let sessionService: {
    getSession: sinon.SinonStub;
    createSession: sinon.SinonStub;
    updateSession: sinon.SinonStub;
    completeAuthentication: sinon.SinonStub;
  };
  let jitService: { provisionUser: sinon.SinonStub };
  let handoff: { issue: sinon.SinonStub; redeem: sinon.SinonStub };
  let samlController: {
    parseRelayState: () => unknown;
    getSamlEmail: sinon.SinonStub;
    signInViaSAML: sinon.SinonStub;
    registerSamlStrategy: sinon.SinonStub;
    takeStartedRequest: (id: string) => Promise<unknown>;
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
    authSteps = SAML_ONLY;
    started = new Map();

    accountState = sinon.stub().resolves({ kind: 'human', isDisabled: false });
    setUserRepository({
      getLiveByEmail: async (orgId: string, email: string) =>
        member && member.email === email && member.orgId === orgId
          ? member
          : null,
      getAccountState: accountState,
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
      updateSession: sinon.stub().resolves(),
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
          hasLoggedIn: true,
        })),
    };
    handoff = {
      issue: sinon.stub().resolves('one-time-code'),
      redeem: sinon.stub(),
    };
    samlController = {
      parseRelayState: () => relayState,
      getSamlEmail: sinon
        .stub()
        .callsFake((profile: any, key: string) => profile[key] ?? null),
      signInViaSAML: sinon.stub().resolves(),
      registerSamlStrategy: sinon.stub(),
      takeStartedRequest: async (id: string) => {
        const record = started.get(id) ?? null;
        started.delete(id);
        return record;
      },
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
    container.bind<any>('SamlDesktopHandoffService').toConstantValue(handoff);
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

  function route(path: string) {
    const router: any = createSamlRouter(container);
    const layer = router.stack.find(
      (l: any) => l.route?.path === path && l.route.methods.post,
    );
    return layer.route.stack[layer.route.stack.length - 1].handle;
  }

  /** A sign-in this server started: saved under `id` with the given client, PKCE challenge and session. */
  function startedHere(id: string, record: Record<string, unknown> = {}) {
    started.set(id, {
      orgId: ORG,
      sessionToken: 'sess',
      client: 'web',
      codeChallenge: CHALLENGE,
      ...record,
    });
  }

  async function callback(
    user: Record<string, unknown> | null = {
      email: 'ada@orga.com',
      orgId: ORG,
    },
    samlIdp: Record<string, unknown> | undefined = {
      orgId: ORG,
      emailKey: 'email',
      // node-saml required this response signed whole (its assertion names no request).
      responseSigned: true,
    },
  ) {
    const res: any = {
      cookie: sinon.stub().returnsThis(),
      redirect: sinon.stub().returnsThis(),
    };
    await route('/signIn/callback')(
      { user, samlIdp, body: {}, query: {}, headers: {}, secure: false },
      res,
      sinon.stub(),
    );
    const issued = handoff.issue.firstCall?.args[0] as
      { accessToken: string } | undefined;
    return {
      redirect: res.redirect.firstCall?.args[0] as string,
      cookie: res.cookie.firstCall?.args as
        [string, string, object] | undefined,
      token: issued
        ? (jwt.verify(issued.accessToken, JWT_SECRET) as {
            orgId: string;
            userId: string;
          })
        : null,
    };
  }

  /** A response to a sign-in this server started, its sign-in session on the first step. */
  function startedCallback(
    user: Record<string, unknown> = { email: 'ada@orga.com', orgId: ORG },
    session: Record<string, unknown> = {},
    samlIdp?: Record<string, unknown>,
    record: Record<string, unknown> = {},
  ) {
    const orgId = user.orgId ?? ORG;
    startedHere('_req', { orgId, ...record });
    sessionService.getSession.resolves({
      token: 'sess',
      orgId,
      userId: 'NOT_FOUND',
      currentStep: 0,
      authConfig: SAML_ONLY,
      ...session,
    });
    return callback({ ...user, inResponseTo: '_req' }, samlIdp);
  }

  it('sends a callback without a SAML profile to the login page', async () => {
    const { redirect, token } = await callback(null);
    expect(redirect).to.equal('http://frontend/login?saml_error=unknown');
    expect(token).to.equal(null);
  });

  it('refuses an assertion no IdP of an organisation verified', async () => {
    const { redirect } = await callback({ email: 'ada@orga.com' }, undefined);
    expect(redirect).to.equal(
      'http://frontend/login?saml_error=missing_org_context',
    );
    expect(handoff.issue.called).to.equal(false);
  });

  it('refuses every IdP-initiated response, signed or not, even for a member, and creates or issues nothing', async () => {
    const idp = { orgId: ORG, emailKey: 'email', responseSigned: true };
    const cases: Array<[Record<string, unknown>, Record<string, unknown>]> = [
      [idp, { orgId: ORG }],
      [{ ...idp, responseSigned: false }, { orgId: ORG }],
      [idp, { orgId: ORG, client: 'web' }],
      [idp, { orgId: ORG, client: 'desktop', state: DESKTOP_STATE }],
    ];
    for (const [samlIdp, relay] of cases) {
      relayState = relay;
      const { redirect, cookie, token } = await callback(
        { email: 'ada@orga.com', orgId: ORG },
        samlIdp,
      );
      // A desktop RelayState only says where to report the refusal: the success page, which hands the app no code.
      expect(
        new URL(redirect).searchParams.get('saml_error'),
        JSON.stringify([samlIdp, relay]),
      ).to.equal('idp_initiated_unavailable');
      expect(cookie).to.equal(undefined);
      expect(token).to.equal(null);
    }
    expect(sessionService.getSession.called).to.equal(false);
    expect(sessionService.createSession.called).to.equal(false);
    expect(jitService.provisionUser.called).to.equal(false);
    expect(handoff.issue.called).to.equal(false);
  });

  describe('a sign-in this server started (the response names its request)', () => {
    it('is held to the client and challenge saved for it, whatever RelayState says', async () => {
      startedHere('_r1');
      relayState = { orgId: ORG };
      sessionService.getSession.resolves({
        token: 'sess',
        orgId: ORG,
        userId: 'NOT_FOUND',
        currentStep: 0,
        authConfig: SAML_ONLY,
      });
      const { token, redirect, cookie } = await callback({
        email: 'ada@orga.com',
        orgId: ORG,
        inResponseTo: '_r1',
      });
      expect(token).to.include({ orgId: ORG, userId: MEMBER_ID });
      expect(handoff.issue.firstCall.args[1]).to.equal(CHALLENGE);
      // The code goes to this browser only, in a cookie the exchange route reads, never in the address.
      expect(redirect).to.equal('http://frontend/auth/sign-in/samlSso/success');
      expect(cookie).to.deep.equal([
        'pipeshub_saml_handoff',
        'one-time-code',
        {
          httpOnly: true,
          secure: false,
          sameSite: 'lax',
          path: '/api/v1/saml/exchange',
          maxAge: 120000,
        },
      ]);
      expect(sessionService.createSession.called).to.equal(false);
    });

    it('is refused when the request is unknown, or already answered', async () => {
      const { redirect } = await callback({
        email: 'ada@orga.com',
        orgId: ORG,
        inResponseTo: '_never',
      });
      expect(redirect).to.equal(
        'http://frontend/login?saml_error=sign_in_restart',
      );
      startedHere('_once');
      sessionService.getSession.resolves({
        token: 'sess',
        orgId: ORG,
        userId: 'NOT_FOUND',
        currentStep: 0,
        authConfig: SAML_ONLY,
      });
      await callback({
        email: 'ada@orga.com',
        orgId: ORG,
        inResponseTo: '_once',
      });
      handoff.issue.resetHistory();
      const again = await callback({
        email: 'ada@orga.com',
        orgId: ORG,
        inResponseTo: '_once',
      });
      expect(again.redirect).to.equal(
        'http://frontend/login?saml_error=sign_in_restart',
      );
      expect(handoff.issue.called).to.equal(false);
    });

    it('restarts when it was saved without a valid challenge or client', async () => {
      for (const record of [
        { codeChallenge: undefined },
        { codeChallenge: 'short' },
        { client: undefined },
        { client: 'desktop', state: undefined },
      ]) {
        handoff.issue.resetHistory();
        startedHere('_bad', record);
        const { redirect } = await callback({
          email: 'ada@orga.com',
          orgId: ORG,
          inResponseTo: '_bad',
        });
        expect(redirect, JSON.stringify(record)).to.include(
          'saml_error=sign_in_restart',
        );
        expect(handoff.issue.called, JSON.stringify(record)).to.equal(false);
      }
    });

    it('hands a desktop sign-in a code bound to its challenge, with its saved state', async () => {
      startedHere('_d', { client: 'desktop', state: DESKTOP_STATE });
      sessionService.getSession.resolves({
        token: 'sess',
        orgId: ORG,
        userId: 'NOT_FOUND',
        currentStep: 0,
        authConfig: SAML_ONLY,
      });
      const { redirect, token, cookie } = await callback({
        email: 'ada@orga.com',
        orgId: ORG,
        inResponseTo: '_d',
      });
      expect(token).to.include({ orgId: ORG, userId: MEMBER_ID });
      expect(handoff.issue.firstCall.args[1]).to.equal(CHALLENGE);
      expect(redirect).to.equal(
        `http://frontend/auth/sign-in/samlSso/success?state=${DESKTOP_STATE}&code=one-time-code`,
      );
      // The desktop app redeems by deep link with its verifier; no browser cookie.
      expect(cookie).to.equal(undefined);
    });

    it('is refused when the assertion names another address than the one it was started for, and issues nothing', async () => {
      const { redirect, token } = await startedCallback(undefined, { email: 'mallory@orga.com' });
      expect(redirect).to.equal('http://frontend/login?saml_error=account_changed');
      expect(token).to.equal(null);
      expect(sessionService.completeAuthentication.called).to.equal(false);
      expect(jitService.provisionUser.called).to.equal(false);
    });

    it('is refused too when that address came with the start and the session has none, as from the sign-in page', async () => {
      const { redirect, token } = await startedCallback(
        undefined,
        { email: '' },
        undefined,
        { email: 'mallory@orga.com' },
      );
      expect(redirect).to.equal('http://frontend/login?saml_error=account_changed');
      expect(token).to.equal(null);
      expect(jitService.provisionUser.called).to.equal(false);
      handoff.issue.resetHistory();
      const same = await startedCallback(undefined, { email: '' }, undefined, {
        email: 'ADA@orga.com',
      });
      expect(same.token).to.include({ orgId: ORG, userId: MEMBER_ID });
    });

    it('signs in when the assertion names the address it was started for, in any case, or none was given', async () => {
      for (const email of [' Ada@OrgA.com ', '', undefined]) {
        const { token } = await startedCallback(undefined, { email });
        expect(token, String(email)).to.include({ orgId: ORG, userId: MEMBER_ID });
        handoff.issue.resetHistory();
      }
    });

    it('restarts when its sign-in session has ended', async () => {
      startedHere('_gone');
      const { redirect } = await callback({
        email: 'ada@orga.com',
        orgId: ORG,
        inResponseTo: '_gone',
      });
      expect(redirect).to.equal(
        'http://frontend/login?saml_error=sign_in_restart',
      );
    });
  });

  it('refuses an org without an auth config or without SAML in its steps', async () => {
    for (const steps of [null, undefined, [{}], [step(1, 'password')]]) {
      authSteps = steps;
      const { redirect } = await startedCallback();
      expect(redirect, JSON.stringify(steps)).to.equal(
        'http://frontend/login?saml_error=saml_sso_disabled',
      );
    }
    expect(handoff.issue.called).to.equal(false);
  });

  it('reports a desktop sign-in error through the success page, keeping its state', async () => {
    relayState = { orgId: ORG, client: 'desktop', state: DESKTOP_STATE };
    authSteps = [];
    const { redirect } = await callback({
      email: 'ada@orga.com',
      orgId: ORG,
      inResponseTo: '_x',
    });
    expect(redirect).to.equal(
      `http://frontend/auth/sign-in/samlSso/success?state=${DESKTOP_STATE}&saml_error=sign_in_restart`,
    );
  });

  it('refuses an assertion without a valid email in the configured attribute', async () => {
    samlController.getSamlEmail.returns(null);
    const { redirect } = await startedCallback();
    expect(redirect).to.equal('http://frontend/login?saml_error=unknown');
    expect(samlController.getSamlEmail.firstCall.args[1]).to.equal('email');
    expect(jitService.provisionUser.called).to.equal(false);
    expect(handoff.issue.called).to.equal(false);
  });

  it('reports a non-Error failure as unknown', async () => {
    samlController.getSamlEmail.callsFake(() => {
      throw 'not an Error';
    });
    const { redirect } = await startedCallback();
    expect(redirect).to.equal('http://frontend/login?saml_error=unknown');
  });

  describe('policies of more than one step', () => {
    it('refuses SAML on a step of the session that does not allow it, and issues nothing', async () => {
      startedHere('_p');
      sessionService.getSession.resolves({
        token: 'sess',
        orgId: ORG,
        userId: 'NOT_FOUND',
        currentStep: 0,
        authConfig: [step(1, 'password'), step(2, 'samlSso')],
      });
      authSteps = [step(1, 'password'), step(2, 'samlSso')];
      const { redirect, token } = await callback({
        email: 'ada@orga.com',
        orgId: ORG,
        inResponseTo: '_p',
      });
      expect(redirect).to.equal(
        'http://frontend/login?saml_error=saml_sso_disabled',
      );
      expect(token).to.equal(null);
      expect(handoff.issue.called).to.equal(false);
      expect(accountState.called).to.equal(false); // generateAuthToken never ran
      expect(sessionService.completeAuthentication.called).to.equal(false);
    });

    it('records SAML as passed and issues no tokens when a step remains after it', async () => {
      startedHere('_m');
      const session = {
        token: 'sess',
        orgId: ORG,
        userId: 'NOT_FOUND',
        currentStep: 0,
        authConfig: [step(1, 'samlSso'), step(2, 'otp')],
      };
      sessionService.getSession.resolves(session);
      const { redirect, token } = await callback({
        email: 'ada@orga.com',
        orgId: ORG,
        inResponseTo: '_m',
      });
      expect(redirect).to.equal(
        'http://frontend/login?saml_error=sign_in_next_step',
      );
      expect(token).to.equal(null);
      expect(handoff.issue.called).to.equal(false);
      expect(accountState.called).to.equal(false);
      expect(sessionService.updateSession.firstCall.args[0]).to.include({
        currentStep: 1,
        userId: MEMBER_ID,
      });
      expect(sessionService.completeAuthentication.called).to.equal(false);
    });

    it('accepts the same account on a later step, and refuses another one', async () => {
      startedHere('_s2');
      const at2 = (userId: string) => ({
        token: 'sess',
        orgId: ORG,
        userId,
        currentStep: 1,
        sst: Date.now(),
        authConfig: [step(1, 'password'), step(2, 'samlSso')],
      });
      sessionService.getSession.resolves(at2(MEMBER_ID));
      expect(
        (
          await callback({
            email: 'ada@orga.com',
            orgId: ORG,
            inResponseTo: '_s2',
          })
        ).token,
      ).to.include({ userId: MEMBER_ID });

      handoff.issue.resetHistory();
      startedHere('_s3');
      sessionService.getSession.resolves(at2('someone-else'));
      const { redirect, token } = await callback({
        email: 'ada@orga.com',
        orgId: ORG,
        inResponseTo: '_s3',
      });
      expect(redirect).to.equal(
        'http://frontend/login?saml_error=account_changed',
      );
      expect(token).to.equal(null);
    });

    it('asks to sign in again when the first step carries no start', async () => {
      startedHere('_s4');
      sessionService.getSession.resolves({
        token: 'sess',
        orgId: ORG,
        userId: MEMBER_ID,
        currentStep: 1,
        authConfig: [step(1, 'password'), step(2, 'samlSso')],
      });
      const { redirect, token } = await callback({
        email: 'ada@orga.com',
        orgId: ORG,
        inResponseTo: '_s4',
      });
      expect(token).to.equal(null);
      expect(redirect).to.include('saml_error=unknown');
      expect(sessionService.completeAuthentication.called).to.equal(false);
    });

    it('provisions an account the session marked as not found, only when SAML JIT is on for it', async () => {
      member = null;
      const session = (jitConfig?: Record<string, boolean>) => ({
        token: 'sess',
        orgId: ORG,
        userId: 'NOT_FOUND',
        currentStep: 0,
        authConfig: SAML_ONLY,
        ...(jitConfig ? { jitConfig } : {}),
      });
      for (const jit of [{ saml: false }, undefined]) {
        startedHere('_j');
        sessionService.getSession.resolves(session(jit));
        expect(
          (
            await callback({
              email: 'ada@orga.com',
              orgId: ORG,
              inResponseTo: '_j',
            })
          ).redirect,
        ).to.equal('http://frontend/login?saml_error=jit_disabled');
      }
      expect(jitService.provisionUser.called).to.equal(false);
      startedHere('_j');
      sessionService.getSession.resolves(session({ saml: true }));
      const { token } = await callback({
        email: 'ada@orga.com',
        orgId: ORG,
        inResponseTo: '_j',
      });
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
      // the first layer only takes the start of the session
      return layer.route.stack[1].handle;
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
          'http://frontend/login?saml_error=logout_unsupported',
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

    it('sends a desktop sign-in failure back through the success page, as a fixed code', () => {
      relayState = { orgId: ORG, client: 'desktop', state: DESKTOP_STATE };
      const authenticate = sinon
        .stub(passport, 'authenticate')
        .returns(((_req: any, _res: any, next: any) =>
          next(new Error('Invalid signature'))) as never);
      const { redirect, next } = run({});
      expect(authenticate.firstCall.args[1].failureRedirect).to.equal(
        `http://frontend/auth/sign-in/samlSso/success?state=${DESKTOP_STATE}&saml_error=auth_failed`,
      );
      expect(redirect).to.equal(
        `http://frontend/auth/sign-in/samlSso/success?state=${DESKTOP_STATE}&saml_error=auth_failed`,
      );
      expect(next.called).to.equal(false);
    });

    it('never passes the error text of a response or the library on to the page', () => {
      const failures: unknown[] = [
        '<script>alert(1)</script>',
        { message: 'Responder: user is locked out, call 555-0100' },
      ];
      sinon
        .stub(passport, 'authenticate')
        .callsFake(
          (() => (_req: any, _res: any, next: any) =>
            next(failures.shift())) as never,
        );
      expect(run({}).redirect).to.equal(
        'http://frontend/login?saml_error=auth_failed',
      );
      expect(run({}).redirect).to.equal(
        'http://frontend/login?saml_error=auth_failed',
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

  it('maps any code outside the fixed set to unknown', () => {
    for (const code of SAML_ERROR_CODES)
      expect(samlErrorCode(code)).to.equal(code);
    for (const code of ['Invalid signature', '<b>x</b>', '', 'jit_Disabled'])
      expect(samlErrorCode(code)).to.equal('unknown');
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
          { body: { code: 'c', codeVerifier: 'v' }, headers: {} },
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
        await route(path)({ body: { code: 'c' }, headers: {} }, res, next);
        expect(next.firstCall.args[0]).to.equal(refusal);
      });
    }
  });

  describe('audit lines', () => {
    const auditLines = (stub: sinon.SinonStub) =>
      stub.getCalls().map((call) => ({
        event: call.args[0] as string,
        ...(call.args[1] as object),
      }));

    it('writes one line for a refusal and one for a sign-in, without the email', async () => {
      const auditInfo = sinon.stub(
        Logger.getInstance({ service: 'audit' }),
        'info',
      );
      member = null;
      await startedCallback({ email: 'new@orga.com', orgId: ORG });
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
      await startedCallback();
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

    it('shows the verified org only when it is a well-formed id', async () => {
      const auditInfo = sinon.stub(
        Logger.getInstance({ service: 'audit' }),
        'info',
      );
      member = null;
      const odd = 'not-an-id@evil.test';
      await startedCallback(
        { email: 'new@orga.com', orgId: odd },
        {},
        { orgId: odd, emailKey: 'email', responseSigned: false },
      );
      const [line] = auditLines(auditInfo);
      expect(line).to.include({
        event: 'auth.sign_in',
        outcome: 'failure',
        reason: 'no_account',
      });
      expect(line).to.not.have.property('org_id');
    });
  });
});
