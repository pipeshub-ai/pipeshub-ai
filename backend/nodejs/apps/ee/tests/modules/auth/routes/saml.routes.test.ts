// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import jwt from 'jsonwebtoken';
import express from 'express';
import type { Server } from 'http';
import type { AddressInfo } from 'net';
import { createHash, generateKeyPairSync, randomBytes } from 'crypto';
import { inflateRawSync } from 'zlib';
import { Container } from 'inversify';
import { createSamlRouter } from '../../../../../src/ee/modules/auth/routes/saml.routes';
import { SamlController } from '../../../../../src/ee/modules/auth/controller/saml.controller';
import { SamlDesktopHandoffService } from '../../../../../src/ee/modules/auth/services/samlDesktopHandoff.service';
import { ConfigurationManagerServiceCommand } from '../../../../../src/libs/commands/configuration_manager/cm.service.command';
import { ServiceUnavailableError, UnauthorizedError } from '../../../../../src/libs/errors/http.errors';
import { setActivityRepository } from '../../../../../src/libs/repositories/activity';
import { sessionEndNow, setSessionClockSource } from '../../../../../src/libs/utils/session-clock';
import { InProcessCacheService } from '../../../../../src/libs/services/redis.service';
import type { ICacheService } from '../../../../../src/libs/services/cache/cacheService.interface';
import { setUserRepository } from '../../../../../src/libs/repositories/user';
import { setOrgRepository } from '../../../../../src/libs/repositories/org';
import { setOrgAuthConfigRepository } from '../../../../../src/libs/repositories/org-auth-config';
import { setSessionFamilyRepository } from '../../../../../src/libs/repositories/session-family';
// eslint-disable-next-line @typescript-eslint/no-require-imports
const { SignedXml } = require('xml-crypto');

const ORG_A = '64b000000000000000000a01';
const ORG_B = '64b000000000000000000b01';
const JWT_SECRET = 'jwt-secret';
const SAML_ONLY = [{ order: 1, allowedMethods: [{ type: 'samlSso' }] }];

interface FakeUser {
  _id: string;
  email: string;
  orgId: string;
  fullName: string;
  role: string;
  hasLoggedIn?: boolean;
}

const victimInOrgB: FakeUser = {
  _id: '64c0000000000000000000b1',
  email: 'victim@orgb.com',
  orgId: ORG_B,
  fullName: 'Victim B',
  role: 'admin',
  hasLoggedIn: true,
};

/** The repositories every test here reads, over `users`. */
function fakeStores(users: FakeUser[], lookups: Array<[string, string]> = []) {
  setUserRepository({
    getLiveByEmail: async (orgId: string, email: string) => {
      lookups.push([orgId, email]);
      return users.find((u) => u.email === email && u.orgId === orgId) ?? null;
    },
    // generateAuthToken checks the account before issuing a session.
    getAccountState: async () => ({ kind: 'human', isDisabled: false }),
  } as never);
  setOrgRepository({
    getLive: async (id: string) => ({ _id: id, accountType: 'business' }),
    getFirstLive: async () => ({ _id: ORG_A }),
  } as never);
  setOrgAuthConfigRepository({
    getLive: async (orgId: string) => ({
      _id: 'cfg',
      orgId,
      authSteps: SAML_ONLY,
    }),
  } as never);
  setSessionFamilyRepository({ start: async () => undefined } as never);
}

function resetStores(): void {
  setUserRepository();
  setOrgRepository();
  setOrgAuthConfigRepository();
  setSessionFamilyRepository();
}

describe('ee/auth/saml.routes POST /signIn/callback — org scoping (AU-1)', () => {
  let container: Container;
  let users: FakeUser[];
  let sessionService: any;
  let jitService: any;
  let lookups: Array<[string, string]>;
  let handoffIssue: sinon.SinonStub;
  let started: Map<string, Record<string, unknown>>;
  let inResponseTo: string | undefined;
  let session: Record<string, unknown>;

  beforeEach(() => {
    users = [victimInOrgB];
    lookups = [];
    // By default the assertion answers a web sign-in started here for org A.
    inResponseTo = '_req';
    started = new Map([
      ['_req', { orgId: ORG_A, sessionToken: 'sess', client: 'web', codeChallenge: 'a'.repeat(43) }],
    ]);
    session = { token: 'sess', orgId: ORG_A, userId: 'NOT_FOUND', currentStep: 0, authConfig: SAML_ONLY };
    fakeStores(users, lookups);

    sessionService = {
      getSession: sinon.stub().resolves(session),
      createSession: sinon
        .stub()
        .callsFake(async (s: any) => ({ ...s, token: 'new-session' })),
      completeAuthentication: sinon.stub().resolves(),
      updateSession: sinon.stub().resolves(),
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
      parseRelayState: () => ({ orgId: ORG_A }),
      getSamlEmail: (profile: any, key: string) => profile[key],
      registerSamlStrategy: () => undefined,
      takeStartedRequest: async (id: string) => {
        const record = started.get(id) ?? null;
        started.delete(id);
        return record;
      },
    });
    container.bind<any>('JitProvisioningService').toConstantValue(jitService);
    handoffIssue =sinon.stub().resolves('one-time-code');
    container
      .bind<any>('SamlDesktopHandoffService')
      .toConstantValue({ issue: handoffIssue, redeem: sinon.stub() });
    container.bind<any>('Logger').toConstantValue({
      info: sinon.stub(),
      debug: sinon.stub(),
      warn: sinon.stub(),
      error: sinon.stub(),
    });
  });

  afterEach(() => {
    sinon.restore();
    resetStores();
  });

  /** Runs the post-passport handler with an assertion for `email`, as org A's IdP verified it. */
  async function callback(email: string, meanwhile?: () => Promise<void>) {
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
    const next = sinon.stub();
    // the first layer takes the start of the session, before the assertion is checked
    const context: { signInStart?: number } = {};
    const raised = await new Promise<unknown>((resolve) => layer.route.stack[0].handle(context, res, resolve));
    if (raised !== undefined) return { redirect: undefined, raised, token: null, refresh: null };
    await meanwhile?.();
    await handler(
      {
        ...context,
        user: {
          email,
          orgId: ORG_A,
          ...(inResponseTo ? { inResponseTo } : {}),
        },
        samlIdp: { orgId: ORG_A, emailKey: 'email', responseSigned: true },
        body: {},
        query: {},
        headers: {},
      },
      res,
      next,
    );
    // Tokens are never set as cookies; the only cookie is the one-time handoff code.
    for (const call of res.cookie.getCalls()) {
      expect(call.args[0]).to.equal('pipeshub_saml_handoff');
    }
    const issued = handoffIssue.firstCall?.args[0] as
      { accessToken: string; refreshToken: string } | undefined;
    return {
      redirect: res.redirect.firstCall?.args[0] as string | undefined,
      raised: next.firstCall?.args[0] as unknown,
      token: issued
        ? (jwt.verify(issued.accessToken, JWT_SECRET) as {
            orgId: string;
            userId: string;
            sst: number;
          })
        : null,
      refresh: issued
        ? (jwt.decode(issued.refreshToken) as { userId: string; sid?: string; sst: number })
        : null,
    };
  }

  it('does not return an org-B token for an org-B-only email asserted by org A', async () => {
    const { redirect, token } = await callback('victim@orgb.com');
    expect(token).to.equal(null);
    expect(redirect).to.include('saml_error=jit_disabled');
    expect(lookups[0]).to.deep.equal([ORG_A, 'victim@orgb.com']);
  });

  it('with JIT on, provisions that email into org A instead of signing into org B', async () => {
    session.jitConfig = { saml: true };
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

  it('gives both tokens of one sign-in the same session start, however long the steps between them take', async () => {
    users.push({
      ...victimInOrgB,
      _id: '64c0000000000000000000a1',
      orgId: ORG_A,
      role: 'member',
      hasLoggedIn: false,
    });
    container.rebind<any>('IamService').toConstantValue({
      updateUser: () => new Promise((resolve) => setTimeout(resolve, 30)),
    });
    const { token, refresh } = await callback('victim@orgb.com');
    expect(token?.sst).to.be.a('number');
    expect(refresh?.sst).to.equal(token?.sst);
  });

  it('asks to start again when the account was signed out before the token is issued', async () => {
    users.push({ ...victimInOrgB, _id: '64c0000000000000000000a1', orgId: ORG_A, role: 'member' });
    let ending: { activityType: string; createdAt: Date } | null = null;
    setActivityRepository({ latestSessionEnding: async () => ending, record: async () => undefined } as never);
    try {
      const { redirect, token } = await callback('victim@orgb.com', async () => {
        ending = { activityType: 'LOGOUT', createdAt: new Date(sessionEndNow()) };
      });
      expect(token).to.equal(null);
      expect(redirect).to.include('saml_error=unknown');
    } finally {
      setActivityRepository();
    }
  });

  it('asks to start again, not 503, when the account cannot start a new session for a while: the assertion is used up', async () => {
    users.push({ ...victimInOrgB, _id: '64c0000000000000000000a1', orgId: ORG_A, role: 'member' });
    const ahead = { activityType: 'LOGOUT', createdAt: new Date(Date.now() + 3_600_000) };
    setActivityRepository({ latestSessionEnding: async () => ahead, record: async () => undefined } as never);
    try {
      const { redirect, raised, token } = await callback('victim@orgb.com');
      expect([raised, token]).to.deep.equal([undefined, null]);
      expect(redirect).to.include('saml_error=unknown');
    } finally {
      setActivityRepository();
    }
  }).timeout(6000);

  it('answers 503, not a SAML refusal, when a session cannot start now, and keeps the sign-in session', async () => {
    users.push({ ...victimInOrgB, _id: '64c0000000000000000000a1', orgId: ORG_A, role: 'member' });
    setSessionClockSource(async () => { throw new Error('no store'); });
    try {
      const { redirect, raised, token } = await callback('victim@orgb.com');
      expect(raised).to.be.instanceOf(ServiceUnavailableError);
      expect([redirect, token]).to.deep.equal([undefined, null]);
      expect(sessionService.completeAuthentication.called).to.equal(false);
    } finally {
      setSessionClockSource(async () => Date.now());
    }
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

  it('refuses a session that was started for a different org than the one whose IdP signed', async () => {
    inResponseTo = '_req-b';
    started.set('_req-b', {
      orgId: ORG_A,
      sessionToken: 'org-b-session',
      client: 'web',
      codeChallenge: 'a'.repeat(43),
    });
    sessionService.getSession.resolves({
      orgId: ORG_B,
      userId: victimInOrgB._id,
      currentStep: 0,
      authConfig: SAML_ONLY,
    });
    const { redirect, token } = await callback('victim@orgb.com');
    expect(token).to.equal(null);
    expect(redirect).to.include('saml_error=auth_failed');
    expect(sessionService.completeAuthentication.called).to.equal(false);
  });

  it('refuses to mint a token if the resolved account is not in the org whose IdP signed', async () => {
    session.jitConfig = { saml: true };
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

    it('binds a web sign-in code to the PKCE challenge saved when it started', async () => {
      member();
      inResponseTo = '_req-web';
      started.set('_req-web', {
        orgId: ORG_A,
        sessionToken: 'sess',
        client: 'web',
        codeChallenge: CHALLENGE,
      });
      sessionService.getSession.resolves({
        orgId: ORG_A,
        userId: 'NOT_FOUND',
        currentStep: 0,
        token: 'sess',
        authConfig: SAML_ONLY,
      });
      const { redirect, token } = await callback('victim@orgb.com');
      expect(token?.orgId).to.equal(ORG_A);
      expect(handoffIssue.firstCall.args[1]).to.equal(CHALLENGE);
      expect(redirect).to.equal('http://frontend/auth/sign-in/samlSso/success');
    });

    it('makes an SP-initiated sign-in without a challenge restart instead of issuing a code', async () => {
      member();
      inResponseTo = '_req-plain';
      started.set('_req-plain', { orgId: ORG_A, sessionToken: 'sess' });
      const { redirect, token } = await callback('victim@orgb.com');
      expect(token).to.equal(null);
      expect(handoffIssue.called).to.equal(false);
      expect(redirect).to.include('saml_error=sign_in_restart');
    });

    it('issues no code for an IdP-initiated sign-in, which names no request', async () => {
      member();
      inResponseTo = undefined;
      const { redirect, token } = await callback('victim@orgb.com');
      expect(token).to.equal(null);
      expect(handoffIssue.called).to.equal(false);
      expect(redirect).to.include('saml_error=idp_initiated_unavailable');
    });
  });
});

/** A SAML response from a test IdP, its assertion signed with `key`. */
function samlResponse(
  key: string,
  options: {
    email: string;
    acs: string;
    audience: string;
    inResponseTo?: string;
    /** Name the request on the unsigned Response only, not in the signed assertion. */
    onResponseOnly?: boolean;
    /** Sign the whole Response too, as an IdP-initiated sign-in needs. */
    signResponse?: boolean;
  },
): string {
  const now = new Date();
  const later = new Date(now.getTime() + 4 * 60_000);
  const responseIrt = options.inResponseTo
    ? ` InResponseTo="${options.inResponseTo}"`
    : '';
  const irt = options.onResponseOnly ? '' : responseIrt;
  const assertion =
    `<saml:Assertion xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion" ID="_a${randomBytes(8).toString('hex')}" Version="2.0" IssueInstant="${now.toISOString()}">` +
    `<saml:Issuer>https://idp.test</saml:Issuer><saml:Subject><saml:NameID>${options.email}</saml:NameID>` +
    `<saml:SubjectConfirmation Method="urn:oasis:names:tc:SAML:2.0:cm:bearer"><saml:SubjectConfirmationData NotOnOrAfter="${later.toISOString()}" Recipient="${options.acs}"${irt}/></saml:SubjectConfirmation></saml:Subject>` +
    `<saml:Conditions NotBefore="${now.toISOString()}" NotOnOrAfter="${later.toISOString()}"><saml:AudienceRestriction><saml:Audience>${options.audience}</saml:Audience></saml:AudienceRestriction></saml:Conditions>` +
    `<saml:AuthnStatement AuthnInstant="${now.toISOString()}"><saml:AuthnContext><saml:AuthnContextClassRef>urn:oasis:names:tc:SAML:2.0:ac:classes:Password</saml:AuthnContextClassRef></saml:AuthnContext></saml:AuthnStatement>` +
    `<saml:AttributeStatement><saml:Attribute Name="email"><saml:AttributeValue>${options.email}</saml:AttributeValue></saml:Attribute></saml:AttributeStatement></saml:Assertion>`;
  const sig = new SignedXml({
    privateKey: key,
    canonicalizationAlgorithm: 'http://www.w3.org/2001/10/xml-exc-c14n#',
    signatureAlgorithm: 'http://www.w3.org/2001/04/xmldsig-more#rsa-sha256',
  });
  sig.addReference({
    xpath: "//*[local-name(.)='Assertion']",
    transforms: [
      'http://www.w3.org/2000/09/xmldsig#enveloped-signature',
      'http://www.w3.org/2001/10/xml-exc-c14n#',
    ],
    digestAlgorithm: 'http://www.w3.org/2001/04/xmlenc#sha256',
  });
  sig.computeSignature(assertion, {
    location: { reference: "//*[local-name(.)='Issuer']", action: 'after' },
  });
  const xml =
    `<samlp:Response xmlns:samlp="urn:oasis:names:tc:SAML:2.0:protocol" ID="_r${randomBytes(6).toString('hex')}" Version="2.0" IssueInstant="${now.toISOString()}" Destination="${options.acs}"${responseIrt}>` +
    `<samlp:Status><samlp:StatusCode Value="urn:oasis:names:tc:SAML:2.0:status:Success"/></samlp:Status>${sig.getSignedXml()}</samlp:Response>`;
  if (!options.signResponse) return Buffer.from(xml).toString('base64');
  const whole = new SignedXml({
    privateKey: key,
    canonicalizationAlgorithm: 'http://www.w3.org/2001/10/xml-exc-c14n#',
    signatureAlgorithm: 'http://www.w3.org/2001/04/xmldsig-more#rsa-sha256',
  });
  whole.addReference({
    xpath: "/*[local-name(.)='Response']",
    transforms: [
      'http://www.w3.org/2000/09/xmldsig#enveloped-signature',
      'http://www.w3.org/2001/10/xml-exc-c14n#',
    ],
    digestAlgorithm: 'http://www.w3.org/2001/04/xmlenc#sha256',
  });
  whole.computeSignature(xml, {
    location: {
      reference: "/*[local-name(.)='Response']/*[local-name(.)='Status']",
      action: 'before',
    },
  });
  return Buffer.from(whole.getSignedXml()).toString('base64');
}

describe('ee/auth/saml.routes with real signed responses', () => {
  const ACS = 'http://auth/api/v1/saml/signIn/callback';
  const VERIFIER = 'v'.repeat(64);
  const CHALLENGE = createHash('sha256').update(VERIFIER).digest('base64url');
  let privateKey: string;
  let publicKey: string;
  let server: Server;
  let baseUrl: string;
  let handoff: SamlDesktopHandoffService;
  let issue: sinon.SinonSpy;
  let session: Record<string, unknown>;
  let jit: Record<string, unknown>;

  before(() => {
    const pair = generateKeyPairSync('rsa', { modulusLength: 2048 });
    privateKey = pair.privateKey
      .export({ type: 'pkcs8', format: 'pem' })
      .toString();
    publicKey = pair.publicKey
      .export({ type: 'spki', format: 'pem' })
      .toString();
  });

  beforeEach(async () => {
    fakeStores([
      {
        _id: '64c0000000000000000000a1',
        email: 'ada@orga.com',
        orgId: ORG_A,
        fullName: 'Ada',
        role: 'member',
        hasLoggedIn: true,
      },
    ]);
    sinon
      .stub(ConfigurationManagerServiceCommand.prototype, 'execute')
      .resolves({
        statusCode: 200,
        data: {
          certificate: publicKey,
          entryPoint: 'https://idp.test/sso',
          emailKey: 'email',
        },
      } as never);
    const cache = new InProcessCacheService();
    const config = {
      frontendUrl: 'http://frontend',
      jwtSecret: JWT_SECRET,
      scopedJwtSecret: 'scoped-secret',
      cmBackend: 'http://cm',
      authBackend: 'http://auth',
      samlIssuer: 'pipeshub',
    };
    const logger = {
      info: sinon.stub(),
      debug: sinon.stub(),
      warn: sinon.stub(),
      error: sinon.stub(),
    };
    session = {
      token: 'sess',
      orgId: ORG_A,
      userId: 'NOT_FOUND',
      currentStep: 0,
      authConfig: SAML_ONLY,
    };
    const sessionService = {
      getSession: async (token: string) => (token === 'sess' ? session : null),
      createSession: async (s: any) => ({ ...s, token: 'new-session' }),
      completeAuthentication: async () => undefined,
      updateSession: async () => undefined,
    };
    handoff = new SamlDesktopHandoffService(cache);
    issue = sinon.spy(handoff, 'issue');
    const container = new Container();
    container.bind<any>('AppConfig').toConstantValue(config);
    container.bind<any>('Logger').toConstantValue(logger);
    container.bind<any>('SessionService').toConstantValue(sessionService);
    container
      .bind<any>('IamService')
      .toConstantValue({ updateUser: async () => undefined });
    jit = {};
    container.bind<any>('JitProvisioningService').toConstantValue(jit);

    container
      .bind<any>('SamlController')
      .toConstantValue(
        new SamlController(
          config as never,
          logger as never,
          sessionService as never,
          cache,
        ),
      );
    container.bind<any>('SamlDesktopHandoffService').toConstantValue(handoff);
    const app = express();
    app.use(express.urlencoded({ extended: true }));
    app.use(express.json());
    app.use('/api/v1/saml', createSamlRouter(container));
    app.use(
      (
        err: unknown,
        _req: express.Request,
        res: express.Response,
        _next: express.NextFunction,
      ) => {
        res.status(err instanceof UnauthorizedError ? 401 : 500).json({});
      },
    );
    server = await new Promise<Server>((resolve) => {
      const s = app.listen(0, '127.0.0.1', () => resolve(s));
    });
    baseUrl = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
  });

  afterEach(async () => {
    sinon.restore();
    resetStores();
    await new Promise<void>((resolve) => server.close(() => resolve()));
  });

  /** The handoff cookie the last callback set in the browser, as its Set-Cookie line. */
  let browserCookie: string | undefined;
  const post = async (body: Record<string, string>) => {
    const res = await fetch(`${baseUrl}/api/v1/saml/signIn/callback`, {
      method: 'POST',
      redirect: 'manual',
      headers: { 'content-type': 'application/x-www-form-urlencoded' },
      body: new URLSearchParams(body).toString(),
    });
    browserCookie = res.headers
      .getSetCookie()
      .find((c) => c.startsWith('pipeshub_saml_handoff='));
    return new URL(res.headers.get('location') ?? '', 'http://x');
  };

  /** Posts to the exchange route with `body`, and with `cookie` as a browser holding it would. */
  const exchange = async (body: Record<string, string>, cookie?: string) => {
    const res = await fetch(`${baseUrl}/api/v1/saml/exchange`, {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        ...(cookie ? { cookie: cookie.split(';')[0] } : {}),
      },
      body: JSON.stringify(body),
    });
    return {
      status: res.status,
      tokens:
        res.status === 200
          ? ((await res.json()) as { accessToken: string })
          : null,
      setCookie: res.headers.getSetCookie(),
    };
  };

  const idpInitiated = () =>
    post({
      SAMLResponse: samlResponse(privateKey, {
        email: 'ada@orga.com',
        acs: ACS,
        audience: 'pipeshub',
        signResponse: true,
      }),
    });

  /** Starts a web sign-in and returns the ID of the AuthnRequest it sends to the IdP. */
  const startWebSignIn = async (): Promise<string> => {
    const start = await fetch(
      `${baseUrl}/api/v1/saml/signIn?sessionToken=sess&client=web&code_challenge=${CHALLENGE}`,
      {
        redirect: 'manual',
      },
    );
    const sent =
      new URL(start.headers.get('location') ?? '').searchParams.get(
        'SAMLRequest',
      ) ?? '';
    return (
      /ID="([^"]+)"/.exec(
        inflateRawSync(Buffer.from(sent, 'base64')).toString(),
      )?.[1] ?? ''
    );
  };

  /** Starts a web sign-in and posts the IdP's signed answer to it, as the browser that started it would. */
  const signIn = async () =>
    post({
      SAMLResponse: samlResponse(privateKey, {
        email: 'ada@orga.com',
        acs: ACS,
        audience: 'pipeshub',
        inResponseTo: await startWebSignIn(),
      }),
      RelayState: Buffer.from(JSON.stringify({})).toString('base64'),
    });

  it('accepts a response once: posting the same response again issues nothing', async () => {
    const response = samlResponse(privateKey, {
      email: 'ada@orga.com',
      acs: ACS,
      audience: 'pipeshub',
      inResponseTo: await startWebSignIn(),
    });
    const first = await post({ SAMLResponse: response, RelayState: Buffer.from(JSON.stringify({})).toString('base64') });
    expect(first.pathname).to.equal('/auth/sign-in/samlSso/success');
    expect(first.search).to.equal('');
    expect(browserCookie).to.match(/^pipeshub_saml_handoff=[0-9a-f]{64};/);
    expect(issue.callCount).to.equal(1);

    const replayed = await post({ SAMLResponse: response, RelayState: Buffer.from(JSON.stringify({})).toString('base64') });
    expect(replayed.pathname).to.equal('/login');
    expect(replayed.searchParams.get('saml_error')).to.equal('auth_failed');
    expect(issue.callCount).to.equal(1);
  });

  it('signs a sign-in started here into the install organisation, whatever org RelayState names', async () => {
    const provisionUser = sinon
      .stub()
      .rejects(new Error('must not create an account'));
    jit.provisionUser = provisionUser;
    const back = await post({
      SAMLResponse: samlResponse(privateKey, {
        email: 'ada@orga.com',
        acs: ACS,
        audience: 'pipeshub',
        inResponseTo: await startWebSignIn(),
      }),
      RelayState: Buffer.from(JSON.stringify({ orgId: ORG_B })).toString(
        'base64',
      ),
    });
    expect(provisionUser.called).to.equal(false);
    expect(back.search).to.equal('');
    const { tokens } = await exchange({ codeVerifier: VERIFIER }, browserCookie);
    expect(jwt.verify(tokens?.accessToken ?? '', JWT_SECRET)).to.include({
      orgId: ORG_A,
    });
  });

  it('keeps the PKCE challenge of an SP-initiated sign-in when RelayState comes back empty', async () => {
    const requestId = await startWebSignIn();
    expect(requestId).to.match(/^_[0-9a-f]{40}$/);

    const stripped = Buffer.from(JSON.stringify({})).toString('base64');
    const back = await post({
      SAMLResponse: samlResponse(privateKey, {
        email: 'ada@orga.com',
        acs: ACS,
        audience: 'pipeshub',
        inResponseTo: requestId,
      }),
      RelayState: stripped,
    });
    expect(back.search).to.equal('');
    expect(browserCookie).to.match(/^pipeshub_saml_handoff=[0-9a-f]{64};/);
    expect(issue.firstCall.args[1]).to.equal(CHALLENGE);
    // Without the verifier of the browser that started it, even its cookie redeems nothing.
    expect((await exchange({}, browserCookie)).status).to.equal(401);
  });

  it('redeems an SP-initiated code with the verifier of the browser that started it', async () => {
    const requestId = await startWebSignIn();
    const back = await post({
      SAMLResponse: samlResponse(privateKey, {
        email: 'ada@orga.com',
        acs: ACS,
        audience: 'pipeshub',
        inResponseTo: requestId,
      }),
      RelayState: Buffer.from(JSON.stringify({})).toString('base64'),
    });
    expect(back.search).to.equal('');
    const { tokens } = await exchange({ codeVerifier: VERIFIER }, browserCookie);
    expect(jwt.verify(tokens?.accessToken ?? '', JWT_SECRET)).to.include({
      orgId: ORG_A,
      userId: '64c0000000000000000000a1',
    });
  });

  it('refuses a response whose request is named only on the unsigned Response, and sets no cookie', async () => {
    const requestId = await startWebSignIn();
    const back = await post({
      SAMLResponse: samlResponse(privateKey, {
        email: 'ada@orga.com',
        acs: ACS,
        audience: 'pipeshub',
        inResponseTo: requestId,
        onResponseOnly: true,
      }),
      RelayState: Buffer.from(JSON.stringify({})).toString('base64'),
    });
    // No signature names the request, so it is IdP-initiated, which is refused.
    expect(back.searchParams.get('saml_error')).to.equal('idp_initiated_unavailable');
    expect(browserCookie).to.equal(undefined);
    expect(issue.called).to.equal(false);
  });

  it('refuses the same response with the request ID stripped, and sets no cookie', async () => {
    await startWebSignIn();
    const back = await post({
      SAMLResponse: samlResponse(privateKey, {
        email: 'ada@orga.com',
        acs: ACS,
        audience: 'pipeshub',
      }),
      RelayState: Buffer.from(JSON.stringify({})).toString('base64'),
    });
    expect(back.searchParams.get('saml_error')).to.equal('idp_initiated_unavailable');
    expect(browserCookie).to.equal(undefined);
    expect(issue.called).to.equal(false);
    expect((await exchange(Object.fromEntries(back.searchParams))).status).to.equal(401);
  });

  it('refuses an IdP-initiated sign-in even when its whole Response is signed, and sets no cookie', async () => {
    // Anyone the IdP knows could post such a response from another site, signing the visitor into their account.
    const back = await idpInitiated();
    expect(back.pathname).to.equal('/login');
    expect(back.searchParams.get('saml_error')).to.equal('idp_initiated_unavailable');
    expect(browserCookie).to.equal(undefined);
    expect(issue.called).to.equal(false);
  });

  it("never attaches a poster's own pending request to another assertion", async () => {
    // The poster starts a sign-in and keeps its verifier, then wraps someone's assertion in a Response naming it.
    const requestId = await startWebSignIn();
    const wrapped = await post({
      SAMLResponse: samlResponse(privateKey, {
        email: 'ada@orga.com',
        acs: ACS,
        audience: 'pipeshub',
        inResponseTo: requestId,
        onResponseOnly: true,
      }),
      RelayState: Buffer.from(JSON.stringify({})).toString('base64'),
    });
    expect(wrapped.searchParams.get('saml_error')).to.equal('idp_initiated_unavailable');
    expect(issue.called).to.equal(false);
    expect(
      (await exchange({ ...Object.fromEntries(wrapped.searchParams), codeVerifier: VERIFIER })).status,
    ).to.equal(401);
    // The poster's request is still pending, untouched: only a response that signs it can answer it.
    await post({
      SAMLResponse: samlResponse(privateKey, {
        email: 'ada@orga.com',
        acs: ACS,
        audience: 'pipeshub',
        inResponseTo: requestId,
      }),
      RelayState: Buffer.from(JSON.stringify({})).toString('base64'),
    });
    expect(issue.firstCall.args[1]).to.equal(CHALLENGE);
  });

  it('gives a second client holding only the success URL, even with the verifier, nothing to redeem', async () => {
    const back = await signIn();
    const leaked = Object.fromEntries(back.searchParams);
    expect((await exchange(leaked)).status).to.equal(401);
    expect((await exchange({ ...leaked, codeVerifier: VERIFIER })).status).to.equal(401);
    // The attempts spent nothing: the browser that followed the callback still signs in.
    expect((await exchange({ codeVerifier: VERIFIER }, browserCookie)).status).to.equal(200);
  });

  it('finishes the sign-in in the browser that followed the callback, once', async () => {
    await signIn();
    expect(browserCookie).to.include('HttpOnly');
    expect(browserCookie).to.include('SameSite=Lax');
    expect(browserCookie).to.include('Path=/api/v1/saml/exchange');
    expect(browserCookie).to.include('Max-Age=120');
    const first = await exchange({ codeVerifier: VERIFIER }, browserCookie);
    expect(first.status).to.equal(200);
    expect(jwt.verify(first.tokens?.accessToken ?? '', JWT_SECRET)).to.include({
      orgId: ORG_A,
    });
    // The exchange clears the cookie, and a replay of it redeems nothing.
    expect(first.setCookie.join()).to.match(/pipeshub_saml_handoff=;.*Expires=Thu, 01 Jan 1970/);
    expect((await exchange({ codeVerifier: VERIFIER }, browserCookie)).status).to.equal(401);
  });

  it('refuses a sign-in started here whose response comes back stripped of its request ID, and issues nothing', async () => {
    await startWebSignIn();
    const back = await idpInitiated();
    expect(back.searchParams.get('saml_error')).to.equal('idp_initiated_unavailable');
    expect(browserCookie).to.equal(undefined);
    expect(issue.called).to.equal(false);
  });

  it('refuses a code with no verifier, from the body or the cookie, and the refusal spends nothing', async () => {
    await signIn();
    const code = /^pipeshub_saml_handoff=([0-9a-f]{64});/.exec(browserCookie ?? '')?.[1];
    expect(code).to.match(/^[0-9a-f]{64}$/);
    expect((await exchange({ code: code ?? '' })).status).to.equal(401);
    expect((await exchange({}, browserCookie)).status).to.equal(401);
    expect((await exchange({ code: code ?? '', codeVerifier: VERIFIER })).status).to.equal(200);
  });

  it('refuses a response to a request this server never sent', async () => {
    const back = await post({
      SAMLResponse: samlResponse(privateKey, {
        email: 'ada@orga.com',
        acs: ACS,
        audience: 'pipeshub',
        inResponseTo: '_never-sent',
      }),
    });
    expect(back.searchParams.get('saml_error')).to.equal('auth_failed');
    expect(issue.called).to.equal(false);
  });

  it('stops after SAML when the sign-in has a further step, and issues no tokens', async () => {
    session.authConfig = [
      { order: 1, allowedMethods: [{ type: 'samlSso' }] },
      { order: 2, allowedMethods: [{ type: 'otp' }] },
    ];
    const requestId = await startWebSignIn();
    const back = await post({
      SAMLResponse: samlResponse(privateKey, {
        email: 'ada@orga.com',
        acs: ACS,
        audience: 'pipeshub',
        inResponseTo: requestId,
      }),
    });
    expect(back.searchParams.get('saml_error')).to.equal('sign_in_next_step');
    expect(issue.called).to.equal(false);
    expect(session).to.include({
      currentStep: 1,
      userId: '64c0000000000000000000a1',
    });
  });
});

describe('ee/auth/SamlDesktopHandoffService redeem', () => {
  /** A cache whose reads and deletes each take a turn of the event loop, as a network round trip does. */
  function slowCache(): ICacheService {
    const values = new Map<string, unknown>();
    const turn = () => new Promise((r) => setImmediate(r));
    return {
      get: async <T>(key: string) => {
        await turn();
        return (values.get(key) as T) ?? null;
      },
      set: async (key: string, value: unknown) => {
        await turn();
        values.set(key, value);
      },
      delete: async (key: string) => {
        await turn();
        values.delete(key);
      },
      take: async <T>(key: string) => {
        // One step, as GETDEL is.
        const value = (values.get(key) as T) ?? null;
        values.delete(key);
        await turn();
        return value;
      },
      setIfAbsent: async () => true,
      increment: async () => 1,
      disconnect: async () => undefined,
      isConnected: () => true,
    };
  }

  const VERIFIER = 'v'.repeat(64);
  const CHALLENGE = createHash('sha256').update(VERIFIER).digest('base64url');

  it('issues no code without the PKCE challenge of the sign-in it ends', async () => {
    const service = new SamlDesktopHandoffService(slowCache());
    for (const challenge of [undefined, '', 'short']) {
      let refused = false;
      await service.issue({ accessToken: 'a', refreshToken: 'r' }, challenge as never).catch(() => {
        refused = true;
      });
      expect(refused, String(challenge)).to.equal(true);
    }
  });

  it('gives the tokens of one code to one of two concurrent redeems; the other is refused', async () => {
    const service = new SamlDesktopHandoffService(slowCache());
    const code = await service.issue({ accessToken: 'a', refreshToken: 'r' }, CHALLENGE);
    const results = await Promise.allSettled([
      service.redeem(code, VERIFIER),
      service.redeem(code, VERIFIER),
    ]);
    expect(results.filter((r) => r.status === 'fulfilled')).to.have.length(1);
    const refused = results.find(
      (r) => r.status === 'rejected',
    ) as PromiseRejectedResult;
    expect(refused.reason).to.be.instanceOf(UnauthorizedError);
  });
});
