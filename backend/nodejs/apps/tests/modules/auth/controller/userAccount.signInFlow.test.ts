import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import bcrypt from 'bcryptjs';
import jwt from 'jsonwebtoken';
import mongoose from 'mongoose';
import axios from 'axios';
import nock from 'nock';
import { LoginTicket } from 'google-auth-library';
import type { NextFunction, RequestHandler, Response } from 'express';
import { Container } from 'inversify';
import {
  UserAccountController,
  EMAIL_MISMATCH,
  PROVIDER_SHARED_NO_EMAIL,
  ACCOUNT_NO_LONGER_ACTIVE,
  SESSION_NO_LONGER_VALID,
  OTP_SEND_FAILED,
  SIGN_IN_ACCOUNT_CHANGED,
  SIGN_IN_CODE_REQUESTED,
  WRONG_EMAIL_OR_PASSWORD,
  WRONG_SIGN_IN_CODE,
} from '../../../../src/modules/auth/controller/userAccount.controller';
import { onPlatformEvent } from '../../../../src/libs/platform-events';
import { IamService } from '../../../../src/modules/auth/services/iam.service';
import { DISABLED_ACCOUNT_SIGN_IN_MESSAGE } from '../../../../src/modules/auth/utils/generateAuthToken';
import * as generateAuthTokenModule from '../../../../src/modules/auth/utils/generateAuthToken';
import { SessionService } from '../../../../src/modules/auth/services/session.service';
import type { Logger } from '../../../../src/libs/services/logger.service';
import { OrgAuthConfig } from '../../../../src/modules/auth/schema/orgAuthConfiguration.schema';
import { UserCredentials } from '../../../../src/modules/auth/schema/userCredentials.schema';
import { MAX_WRONG_CREDENTIAL_ATTEMPTS } from '../../../../src/libs/repositories/credential/types';
import { UserActivities } from '../../../../src/modules/auth/schema/userActivities.schema';
import { Org } from '../../../../src/modules/user_management/schema/org.schema';
import { Users } from '../../../../src/modules/user_management/schema/users.schema';
import * as azureAd from '../../../../src/modules/auth/utils/azureAdTokenValidation';
import {
  BadRequestError,
  ForbiddenError,
  InternalServerError,
  NotFoundError,
  UnauthorizedError,
} from '../../../../src/libs/errors/http.errors';
import { deriveUserActionSecret } from '../../../../src/libs/utils/jwtKeys';
import type { ICacheService } from '../../../../src/libs/services/cache/cacheService.interface';
import type { AuthenticatedServiceRequest } from '../../../../src/libs/middlewares/types';
import { createMockRedisService } from '../../../helpers/mock-redis';
import { createMockQuery } from '../../../helpers/mock-mongo';
import {
  installOrgLifecycle,
  resetOrgLifecycle,
  type OrgLifecycleHook,
} from '../../../../src/libs/org-lifecycle';
import { useCommunitySignInLists } from '../../../helpers/sign-in-lists';
import { samples, sampleValue } from '../../../helpers/metric-samples';
import { AUTH_ATTEMPTS_METRIC } from '../../../../src/plugins/telemetry/modules/auth-metrics';
import { stubGoogleIdTokenCheck } from '../../../helpers/google-id-token';
import { useTelemetryPlugin } from '../../../helpers/telemetry-plugin';

// Drives the real controller and the real SessionService through whole
// sign-ins, step after step, the way the /initAuth and /authenticate routes do.
// Only the outermost I/O is faked: Mongo models, the IAM HTTP service, the mail
// service, the Redis cache behind the session, and the identity providers.

const JWT_SECRET = 'sign-in-flow-jwt-secret';
const IAM_BACKEND = 'http://iam.sign-in-flow.test';
const SCOPED_SECRET = 'sign-in-flow-scoped-secret';
const PASSWORD = 'Correct-Horse-9!';

const orgId = new mongoose.Types.ObjectId().toHexString();
interface DirectoryUser {
  _id: string;
  orgId: string;
  email: string;
  fullName: string;
  role?: string;
  hasLoggedIn: boolean;
}

const alice: DirectoryUser = {
  _id: new mongoose.Types.ObjectId().toHexString(),
  orgId,
  email: 'alice@acme.test',
  fullName: 'Alice Admin',
  role: 'member',
  hasLoggedIn: true,
};
const mallory: DirectoryUser = {
  _id: new mongoose.Types.ObjectId().toHexString(),
  orgId,
  email: 'mallory@acme.test',
  fullName: 'Mallory Member',
  role: 'member',
  hasLoggedIn: true,
};
const directory: Record<string, DirectoryUser> = {
  [alice.email]: alice,
  [mallory.email]: mallory,
};

interface CredentialsDoc {
  [field: string]: unknown;
  isBlocked: boolean;
  wrongCredentialCount: number;
  blockExpiresAt: Date | null;
  hashedOTP?: string;
  save: sinon.SinonStub;
}

function credentialsDoc(fields: Record<string, unknown>): CredentialsDoc {
  const doc: CredentialsDoc = {
    isBlocked: false,
    wrongCredentialCount: 0,
    blockExpiresAt: null,
    save: sinon.stub(),
    ...fields,
  };
  doc.save.resolves(doc);
  return doc;
}

// Fake requests and responses are cast once here, to whatever the handler
// under test declares, instead of at every call.
function fakeRequest<T>(fields: Record<string, unknown>): T {
  return fields as unknown as T;
}

interface ResponseBody {
  [field: string]: unknown;
  message?: string;
  accessToken?: string;
  refreshToken?: string;
  allowedMethods?: string[];
  authProviders?: Record<string, Record<string, unknown>>;
}

interface FakeRes {
  cookie: sinon.SinonStub;
  headers: Record<string, string>;
  statusCode: number;
  body: ResponseBody | undefined;
  status: sinon.SinonStub;
  json: sinon.SinonStub;
  send: sinon.SinonStub;
  setHeader: sinon.SinonStub;
}

function fakeResponse(res: FakeRes): Response {
  return res as unknown as Response;
}

type SignInError = Error & { statusCode?: number };

// The account-locked email is sent in the background; this lets it run.
const settle = () => new Promise((resolve) => setImmediate(resolve));

type StubbedService<K extends string> = Record<K, sinon.SinonStub>;
type TokenClaims = { userId?: string };
type AzureClaims = Awaited<ReturnType<typeof azureAd.validateAzureAdUser>>;
type AzureIdentity = ReturnType<typeof azureAd.microsoftAccountIdentity>;

describe('UserAccountController sign-in flow', () => {
  useTelemetryPlugin();

  useCommunitySignInLists();

  let controller: UserAccountController;
  let sessionService: SessionService;
  let redisStore: Map<string, string>;
  let iamService: StubbedService<
    'getUserByEmail' | 'getUserById' | 'updateUser' | 'checkAdminUser' | 'createOrg'
  >;
  let mailService: StubbedService<'sendMail'>;
  let configService: StubbedService<'getConfig'>;
  let jitService: StubbedService<
    | 'provisionUser'
    | 'extractGoogleUserDetails'
    | 'extractMicrosoftUserDetails'
  >;
  let logger: StubbedService<'info' | 'debug' | 'warn' | 'error'>;
  let credentialsByUser: Record<string, CredentialsDoc | undefined>;
  let activities: Array<Record<string, unknown>>;
  let configuredSteps: string[][];
  let disabledUserIds: Set<string>;

  function orgAuthConfig(steps: string[][]) {
    return {
      orgId,
      authSteps: steps.map((types, i) => ({
        order: i + 1,
        allowedMethods: types.map((type) => ({ type })),
      })),
    };
  }

  function makeRes(): FakeRes {
    const json = sinon.stub();
    const res: FakeRes = {
      cookie: sinon.stub(),
      headers: {},
      statusCode: 200,
      body: undefined,
      status: sinon.stub(),
      json,
      send: json,
      setHeader: sinon.stub(),
    };
    res.status.callsFake((code: number) => {
      res.statusCode = code;
      return res;
    });
    json.callsFake((body: ResponseBody) => {
      res.body = body;
      return res;
    });
    res.setHeader.callsFake((k: string, v: string) => {
      res.headers[k] = v;
      return res;
    });
    return res;
  }

  async function initAuth(steps: string[][], email = alice.email) {
    configuredSteps = steps;
    const res = makeRes();
    const next = sinon.stub();
    await controller.initAuth(fakeRequest({ body: { email } }), fakeResponse(res), next);
    expect(next.called, 'initAuth must not fail').to.be.false;
    return res.headers['x-session-token'] as string;
  }

  // Mirrors authSessionMiddleware: the session is read back from the cache on
  // every request, so whatever a step saved is what the next step sees.
  async function authenticate(
    token: string,
    body: Record<string, unknown>,
    headers: Record<string, string> = {},
  ) {
    const sessionInfo = await sessionService.getSession(token);
    const res = makeRes();
    const next = sinon.stub();
    await controller.authenticate(
      fakeRequest({ body, headers, sessionInfo: sessionInfo ?? undefined, ip: '10.0.0.1' }),
      fakeResponse(res),
      next,
    );
    // Success cases check that `error` is undefined before reading it.
    return { res, next, error: next.firstCall?.args[0] as SignInError };
  }

  beforeEach(() => {
    // Email is set up here; its own tests cover the refusal when it is not.
    sinon.stub(UserAccountController.prototype as unknown as { assertSignInEmailReady: () => Promise<void> }, 'assertSignInEmailReady').resolves()
    redisStore = new Map();
    const redis = createMockRedisService();
    redis.set.callsFake(async (key: string, value: unknown) => {
      redisStore.set(key, JSON.stringify(value));
    });
    redis.get.callsFake(async (key: string) => {
      const raw = redisStore.get(key);
      return raw === undefined ? null : JSON.parse(raw);
    });
    redis.delete.callsFake(async (key: string) => {
      redisStore.delete(key);
    });
    sessionService = new SessionService(redis as unknown as ICacheService);

    iamService = {
      getUserByEmail: sinon.stub().callsFake(async (email: string) => {
        const user = directory[email.toLowerCase()];
        return user
          ? { statusCode: 200, data: { ...user } }
          : { statusCode: 404, data: null };
      }),
      getUserById: sinon.stub(),
      updateUser: sinon.stub().resolves({ statusCode: 200, data: {} }),
      checkAdminUser: sinon.stub(),
      createOrg: sinon.stub(),
    };
    mailService = { sendMail: sinon.stub().resolves({ statusCode: 200 }) };
    configService = { getConfig: sinon.stub() };
    jitService = {
      provisionUser: sinon.stub(),
      extractGoogleUserDetails: sinon.stub().returns({ fullName: 'New Person' }),
      extractMicrosoftUserDetails: sinon.stub().returns({ fullName: 'New Person' }),
    };
    logger = {
      info: sinon.stub(),
      debug: sinon.stub(),
      warn: sinon.stub(),
      error: sinon.stub(),
    };

    const appConfig = {
      cmBackend: 'http://cm',
      frontendUrl: 'http://app',
      jwtSecret: JWT_SECRET,
      scopedJwtSecret: SCOPED_SECRET,
      rsAvailable: 'false',
    };
    controller = new UserAccountController(
      ...([
        appConfig,
        iamService,
        mailService,
        sessionService,
        configService,
        logger,
        jitService,
      ] as unknown as ConstructorParameters<typeof UserAccountController>),
    );

    credentialsByUser = {};
    disabledUserIds = new Set();
    sinon.stub(UserCredentials, 'findOne').callsFake(((filter: { userId: string }) =>
      Promise.resolve(credentialsByUser[String(filter.userId)] ?? null)) as unknown as typeof UserCredentials.findOne);
    sinon.stub(UserCredentials, 'findOneAndUpdate').callsFake(((
      filter: {
        userId: string;
        hashedOTP?: string;
        isBlocked?: { $ne: boolean };
        wrongCredentialCount?: { $lt: number };
      },
      update: {
        $inc?: { wrongCredentialCount?: number };
        $set?: Record<string, unknown>;
        $unset?: Record<string, unknown>;
      },
    ) => {
      const doc = credentialsByUser[String(filter.userId)];
      if (!doc || ('hashedOTP' in filter && doc.hashedOTP !== filter.hashedOTP)) {
        return Promise.resolve(null);
      }
      // An attempt is only reserved while the account is unlocked and under the limit.
      if (
        (filter.isBlocked && doc.isBlocked === true) ||
        (filter.wrongCredentialCount &&
          doc.wrongCredentialCount >= filter.wrongCredentialCount.$lt)
      ) {
        return Promise.resolve(null);
      }
      if (update.$inc?.wrongCredentialCount) {
        doc.wrongCredentialCount += update.$inc.wrongCredentialCount;
      }
      Object.assign(doc, update.$set ?? {});
      for (const field of Object.keys(update.$unset ?? {})) {
        delete doc[field];
      }
      return Promise.resolve(doc);
    }) as unknown as typeof UserCredentials.findOneAndUpdate);
    sinon.stub(UserCredentials, 'updateOne').callsFake(((
      filter: {
        userId: string;
        isBlocked?: { $ne: boolean };
        wrongCredentialCount?: number;
      },
      update: { $set?: Record<string, unknown> },
    ) => {
      const doc = credentialsByUser[String(filter.userId)];
      const matches =
        doc &&
        !(filter.isBlocked && doc.isBlocked === true) &&
        (filter.wrongCredentialCount === undefined ||
          doc.wrongCredentialCount === filter.wrongCredentialCount);
      if (matches) {
        Object.assign(doc, update.$set ?? {});
      }
      return Promise.resolve({});
    }) as unknown as typeof UserCredentials.updateOne);
    configuredSteps = [['password']];
    sinon.stub(Org, 'findOne').callsFake((() =>
      Promise.resolve({ _id: orgId, shortName: 'Acme' })) as unknown as typeof Org.findOne);
    sinon
      .stub(OrgAuthConfig, 'findOne')
      .callsFake((() => Promise.resolve(orgAuthConfig(configuredSteps))) as unknown as typeof OrgAuthConfig.findOne);
    activities = [];
    sinon.stub(UserActivities, 'create').callsFake((async (doc: Record<string, unknown>) => {
      activities.push(doc);
      return doc;
    }) as unknown as typeof UserActivities.create);
    sinon.stub(Users, 'findOne').callsFake(((filter: { _id: string }) => {
      const found = Object.values(directory).find(
        (u) => u._id === String(filter._id),
      );
      return createMockQuery(
        found ? { kind: 'user', isDisabled: disabledUserIds.has(found._id) } : null,
      );
    }) as unknown as typeof Users.findOne);
  });

  afterEach(() => {
    sinon.restore();
  });

  async function givePassword(user: DirectoryUser, password = PASSWORD) {
    credentialsByUser[user._id] = credentialsDoc({
      userId: user._id,
      orgId,
      hashedPassword: await bcrypt.hash(password, 4),
    });
  }

  async function giveOtp(user: DirectoryUser, otp: string) {
    const existing = credentialsByUser[user._id];
    const fields = {
      userId: user._id,
      orgId,
      hashedOTP: await bcrypt.hash(otp, 4),
      otpValidity: Date.now() + 5 * 60 * 1000,
    };
    if (existing) {
      Object.assign(existing, fields);
    } else {
      credentialsByUser[user._id] = credentialsDoc(fields);
    }
  }

  function googleSignsInAs(email: string | undefined) {
    return stubGoogleIdTokenCheck().resolves({
      getPayload: () => (email ? { email, email_verified: true, name: 'Someone' } : { name: 'Someone' }),
    } as unknown as LoginTicket);
  }

  describe('the org lifecycle hook at sign-in', () => {
    afterEach(() => resetOrgLifecycle());

    const refusingHook = (overrides: Partial<Record<keyof OrgLifecycleHook, sinon.SinonStub>> = {}) => {
      const hook: Record<keyof OrgLifecycleHook, sinon.SinonStub> = {
        deleteOrg: sinon.stub().rejects(new Error('not used here')),
        signInPageOrg: sinon.stub().resolves(null),
        notLiveOrgOf: sinon.stub().resolves(null),
        signInRefusal: sinon.stub().resolves({ status: 403, body: { status: 'NOT_NOW', orgName: 'Acme' } }),
        ...overrides,
      };
      installOrgLifecycle({ orgLifecycleHook: hook as unknown as OrgLifecycleHook });
      return hook;
    };

    it("by default, sign-in with no live org reads no org's methods", async () => {
      (Org.findOne as sinon.SinonStub).callsFake((() => Promise.resolve(null)) as unknown as typeof Org.findOne);
      const token = await initAuth([['password']]);
      expect((await sessionService.getSession(token))?.orgId ?? '', 'no org').to.equal('');
    });

    it('with no live org, the sign-in page reads its methods from the org the hook names', async () => {
      (Org.findOne as sinon.SinonStub).callsFake((() => Promise.resolve(null)) as unknown as typeof Org.findOne);
      const hook = refusingHook({ signInPageOrg: sinon.stub().resolves({ _id: orgId, shortName: 'Acme' }) });
      const token = await initAuth([['otp']]);
      expect(hook.signInPageOrg.calledOnce).to.equal(true);
      expect((await sessionService.getSession(token))?.orgId).to.equal(orgId);
    });

    it('a wrong password gets the same refusal as anyone and the hook is never asked', async () => {
      const hook = refusingHook();
      await givePassword(alice);
      const token = await initAuth([['password']]);
      const { res, error } = await authenticate(token, { method: 'password', credentials: { password: 'Wrong-Horse-9!' } });
      expect(error).to.be.instanceOf(BadRequestError);
      expect(error.message).to.equal(WRONG_EMAIL_OR_PASSWORD);
      expect(res.body).to.equal(undefined);
      expect(hook.signInRefusal.called).to.equal(false);
    });

    it("once every credential is proven, the hook's refusal is the answer and no session token is given", async () => {
      const hook = refusingHook();
      await givePassword(alice);
      const token = await initAuth([['password']]);
      const { res, error } = await authenticate(token, { method: 'password', credentials: { password: PASSWORD } });
      expect(error).to.equal(undefined);
      expect(hook.signInRefusal.calledOnceWith(alice._id, { frontendUrl: 'http://app', scopedJwtSecret: SCOPED_SECRET })).to.equal(true);
      expect(res.statusCode).to.equal(403);
      expect(res.body).to.deep.equal({ status: 'NOT_NOW', orgName: 'Acme' });
      expect(res.body).to.not.have.property('accessToken');
    });

    it('a hook that lets the sign-in complete leaves it as it was', async () => {
      refusingHook({ signInRefusal: sinon.stub().resolves(null) });
      await givePassword(alice);
      const token = await initAuth([['password']]);
      const { res, error } = await authenticate(token, { method: 'password', credentials: { password: PASSWORD } });
      expect(error).to.equal(undefined);
      expect(res.body).to.have.property('accessToken');
    });
  });

  describe('the sign-in method has to be one the org allows at this step', () => {
    it('refuses password sign-in when the org only allows Google, even with the right password', async () => {
      await givePassword(alice);
      const token = await initAuth([['google']]);

      const { res, error } = await authenticate(token, {
        method: 'password',
        credentials: { password: PASSWORD },
      });

      expect(error).to.be.instanceOf(BadRequestError);
      expect(error.message).to.match(/isn't turned on/);
      expect(res.body).to.be.undefined;
      expect(await sessionService.getSession(token)).to.not.equal(null);
    });

    it('refuses to let the password from step one stand in for the code step two asks for', async () => {
      await givePassword(alice);
      const token = await initAuth([['password'], ['otp']]);

      const first = await authenticate(token, {
        method: 'password',
        credentials: { password: PASSWORD },
      });
      expect(first.error).to.be.undefined;
      expect(first.res.body).to.include({ status: 'success', nextStep: 1 });
      expect(first.res.body?.allowedMethods).to.deep.equal(['otp']);

      const second = await authenticate(token, {
        method: 'password',
        credentials: { password: PASSWORD },
      });

      expect(second.error).to.be.instanceOf(BadRequestError);
      expect(second.error.message).to.match(/isn't turned on/);
      expect(second.res.body).to.be.undefined;
    });

    it('completes a password-then-code sign-in and ends the sign-in session', async () => {
      await givePassword(alice);
      const token = await initAuth([['password'], ['otp']]);
      await authenticate(token, {
        method: 'password',
        credentials: { password: PASSWORD },
      });
      await giveOtp(alice, '482913');

      const { res, error } = await authenticate(token, {
        method: 'otp',
        credentials: { otp: '482913' },
      });

      expect(error).to.be.undefined;
      expect(res.statusCode).to.equal(200);
      expect(res.body?.message).to.equal('Fully authenticated');
      const access = jwt.verify(String(res.body?.accessToken), JWT_SECRET) as TokenClaims;
      expect(access.userId).to.equal(alice._id);
      const refresh = jwt.verify(
        String(res.body?.refreshToken),
        deriveUserActionSecret(SCOPED_SECRET),
      ) as TokenClaims;
      expect(refresh.userId).to.equal(alice._id);
      expect(await sessionService.getSession(token)).to.equal(null);
    });
  });

  // R41OPS-FU-7 (ADR-WEB-02): a browser asks for its refresh token as an HttpOnly cookie; it never sees it.
  describe('the web app gets its refresh token as a cookie', () => {
    it('sets the __Host- cookie for an https page and leaves the token out of the body', async () => {
      await givePassword(alice);
      const token = await initAuth([['password']]);
      const { res, error } = await authenticate(
        token,
        { method: 'password', credentials: { password: PASSWORD } },
        { 'x-pipeshub-session': 'cookie', origin: 'https://pipeshub.example.com' },
      );
      expect(error).to.be.undefined;
      expect(res.body).to.include({ message: 'Fully authenticated', session: 'cookie' });
      expect(res.body).to.not.have.property('refreshToken');
      expect(res.cookie.calledOnce).to.be.true;
      const [name, value, options] = res.cookie.firstCall.args;
      expect(name).to.equal('__Host-pipeshub_refresh');
      expect(options).to.include({ httpOnly: true, secure: true, sameSite: 'strict', path: '/' });
      expect(options.maxAge).to.be.within(29 * 24 * 3600 * 1000, 30 * 24 * 3600 * 1000);
      const refresh = jwt.verify(String(value), deriveUserActionSecret(SCOPED_SECRET)) as TokenClaims;
      expect(refresh.userId).to.equal(alice._id);
    });

    it('uses the plain-named cookie, without Secure, for an http page (a local install, the from-source split)', async () => {
      await givePassword(alice);
      const token = await initAuth([['password']]);
      const { res } = await authenticate(
        token,
        { method: 'password', credentials: { password: PASSWORD } },
        { 'x-pipeshub-session': 'cookie', origin: 'http://localhost:3001' },
      );
      const [name, , options] = res.cookie.firstCall.args;
      expect(name).to.equal('pipeshub_refresh');
      expect(options).to.include({ httpOnly: true, secure: false, sameSite: 'strict', path: '/api/v1/userAccount/' });
    });

    it('keeps the body for a client that does not ask (the desktop app, scripts, the SDK)', async () => {
      await givePassword(alice);
      const token = await initAuth([['password']]);
      const { res } = await authenticate(token, { method: 'password', credentials: { password: PASSWORD } });
      expect(res.body?.refreshToken).to.be.a('string');
      expect(res.cookie.called).to.be.false;
    });
  });

  describe('every step has to prove the same account', () => {
    it("refuses a Google step two for another member after step one checked Alice's password", async () => {
      await givePassword(alice);
      configService.getConfig.resolves({ data: { clientId: 'google-client' } });
      const token = await initAuth([['password'], ['google']]);
      await authenticate(token, {
        method: 'password',
        credentials: { password: PASSWORD },
      });
      googleSignsInAs(mallory.email);

      const { res, error } = await authenticate(token, {
        method: 'google',
        credentials: 'mallory-google-id-token',
      });

      expect(error).to.be.instanceOf(UnauthorizedError);
      expect(error.message).to.match(/same account/);
      expect(res.body).to.be.undefined;
    });

    it('refuses an unknown Google identity at step two before any account could be created', async () => {
      await givePassword(alice);
      configService.getConfig.resolves({
        data: { clientId: 'google-client', enableJit: true },
      });
      const token = await initAuth([['password'], ['google']]);
      await authenticate(token, {
        method: 'password',
        credentials: { password: PASSWORD },
      });
      // initAuth takes JIT settings from step one's methods only, so turn it on
      // for Google here: the same-account check alone must stop the create.
      const session = await sessionService.getSession(token);
      await sessionService.updateSession({ ...session!, jitConfig: { google: true } });
      googleSignsInAs('stranger@elsewhere.test');

      const { error } = await authenticate(token, {
        method: 'google',
        credentials: 'stranger-google-id-token',
      });

      expect(error).to.be.instanceOf(UnauthorizedError);
      expect(error.message).to.match(/same account/);
      expect(jitService.provisionUser.called).to.be.false;
    });

    it("signs Alice in when step two is Alice's own Google account", async () => {
      await givePassword(alice);
      configService.getConfig.resolves({ data: { clientId: 'google-client' } });
      const token = await initAuth([['password'], ['google']]);
      await authenticate(token, {
        method: 'password',
        credentials: { password: PASSWORD },
      });
      const verify = googleSignsInAs(alice.email);

      const { res, error } = await authenticate(token, {
        method: 'google',
        credentials: 'alice-google-id-token',
      });

      expect(error).to.be.undefined;
      expect(res.body?.message).to.equal('Fully authenticated');
      expect(verify.firstCall.args[0]).to.equal('alice-google-id-token');
      expect(verify.firstCall.args[2]).to.equal('google-client');
      expect(
        (jwt.verify(String(res.body?.accessToken), JWT_SECRET) as TokenClaims).userId,
      ).to.equal(alice._id);
    });

    it("signs Alice in when step two is her Google account sent as Google's { credential } response", async () => {
      await givePassword(alice);
      configService.getConfig.resolves({ data: { clientId: 'google-client' } });
      const token = await initAuth([['password'], ['google']]);
      await authenticate(token, {
        method: 'password',
        credentials: { password: PASSWORD },
      });
      const verify = googleSignsInAs(alice.email);

      const { res, error } = await authenticate(token, {
        method: 'google',
        credentials: { credential: 'alice-google-id-token', select_by: 'btn' },
      });

      expect(error).to.be.undefined;
      expect(res.body?.message).to.equal('Fully authenticated');
      expect(verify.args.map((a) => a[0])).to.deep.equal([
        'alice-google-id-token',
        'alice-google-id-token',
      ]);
    });
  });

  describe('a sign-in code works only once', () => {
    it('refuses the same code a second time after it signed the user in', async () => {
      const first = await initAuth([['otp']]);
      await giveOtp(alice, '731640');
      const ok = await authenticate(first, {
        method: 'otp',
        credentials: { otp: '731640' },
      });
      expect(ok.error).to.be.undefined;
      expect(ok.res.body?.message).to.equal('Fully authenticated');

      const replayToken = await initAuth([['otp']]);

      const replay = await authenticate(replayToken, {
        method: 'otp',
        credentials: { otp: '731640' },
      });

      expect(replay.error).to.be.instanceOf(UnauthorizedError);
      expect(replay.res.body).to.be.undefined;
    });
  });

  describe('the next step tells the browser how to show each provider, without secrets', () => {
    it('lists Google and Microsoft for step two, even from a policy saved before 1.0', async () => {
      await givePassword(alice);
      configService.getConfig.callsFake(async (_b: string, path: string) => {
        if (path.includes('google')) return { data: { clientId: 'g-id' } };
        if (path.includes('microsoft')) return { data: { clientId: 'm-id', tenantId: 't' } };
        return { data: { clientId: 'removed-provider', clientSecret: 'must-not-leak' } };
      });
      // Azure AD is now Microsoft, and generic OAuth is gone.
      const token = await initAuth([
        ['password'],
        ['google', 'azureAd', 'oauth'],
      ]);

      const { res, error } = await authenticate(token, {
        method: 'password',
        credentials: { password: PASSWORD },
      });

      expect(error).to.be.undefined;
      expect(res.body?.allowedMethods).to.deep.equal(['google', 'microsoft']);
      const providers = res.body?.authProviders ?? {};
      expect(Object.keys(providers).sort()).to.deep.equal(['google', 'microsoft']);
      expect(providers.microsoft).to.include({ clientId: 'm-id' });
      expect(JSON.stringify(res.body)).to.not.include('must-not-leak');
    });
  });

  describe('first sign-in', () => {
    it('marks the account as having signed in once the last step passes', async () => {
      const newcomer = { ...alice, hasLoggedIn: false };
      directory[alice.email] = newcomer;
      const setUp: unknown[] = [];
      const stop = onPlatformEvent('user.account_setup.completed', (e) => {
        setUp.push(e);
      });
      try {
        await givePassword(alice);
        const token = await initAuth([['password']]);

        const { res, error } = await authenticate(token, {
          method: 'password',
          credentials: { password: PASSWORD },
        });

        expect(error).to.be.undefined;
        expect(res.body?.message).to.equal('Fully authenticated');
        expect(iamService.updateUser.calledOnce).to.be.true;
        expect(iamService.updateUser.firstCall.args[0]).to.equal(alice._id);
        expect(iamService.updateUser.firstCall.args[1]).to.deep.equal({
          hasLoggedIn: true,
          email: alice.email,
        });
        // Where the account's set-up completes: ids only, never the address.
        expect(setUp).to.deep.equal([
          { orgId: alice.orgId, userId: alice._id },
        ]);
      } finally {
        stop();
        directory[alice.email] = alice;
      }
    });
  });

  describe('external providers', () => {
    it('refuses Google when the token carries no email', async () => {
      configService.getConfig.resolves({ data: { clientId: 'google-client' } });
      const token = await initAuth([['google']]);
      googleSignsInAs(undefined);

      const { error } = await authenticate(token, {
        method: 'google',
        credentials: { credential: 'id-token' },
      });

      expect(error).to.be.instanceOf(UnauthorizedError);
      expect(error.message).to.equal(PROVIDER_SHARED_NO_EMAIL);
    });

    it('refuses an unknown Google identity when JIT is off for Google', async () => {
      configService.getConfig.resolves({ data: { clientId: 'google-client' } });
      const token = await initAuth([['google']]);
      googleSignsInAs('stranger@elsewhere.test');

      const { error } = await authenticate(token, {
        method: 'google',
        credentials: 'id-token',
      });

      expect(error).to.be.instanceOf(BadRequestError);
      expect(error.message).to.match(/Account not found/);
      expect(jitService.provisionUser.called).to.be.false;
    });

    it('creates the account on first Google sign-in when the admin turned JIT on', async () => {
      configService.getConfig.resolves({
        data: { clientId: 'google-client', enableJit: true },
      });
      const token = await initAuth([['google']]);
      const newcomer: DirectoryUser = {
        _id: new mongoose.Types.ObjectId().toHexString(),
        orgId,
        email: 'newcomer@acme.test',
        fullName: 'New Person',
        hasLoggedIn: false,
      };
      jitService.provisionUser.callsFake(async () => {
        directory[newcomer.email] = newcomer;
        return newcomer;
      });
      googleSignsInAs(newcomer.email);

      try {
        const { res, error } = await authenticate(token, {
          method: 'google',
          credentials: 'id-token',
        });

        expect(error).to.be.undefined;
        expect(jitService.provisionUser.firstCall.args.slice(0, 4)).to.deep.equal([
          newcomer.email,
          { fullName: 'New Person' },
          orgId,
          'google',
        ]);
        expect(res.body?.message).to.equal('Fully authenticated');
        expect(activities.some((a) => a.loginMode === 'GOOGLE OAUTH')).to.be.true;
      } finally {
        delete directory[newcomer.email];
      }
    });

    it('signs in with Microsoft when the verified identity matches the account', async () => {
      configService.getConfig.resolves({
        data: { clientId: 'ms-client', tenantId: 'tenant-1' },
      });
      const decoded = { tid: 'tenant-1', email: alice.email };
      sinon.stub(azureAd, 'validateAzureAdUser').resolves(decoded as unknown as AzureClaims);
      sinon
        .stub(azureAd, 'microsoftAccountIdentity')
        .returns({ email: alice.email, emailClaimTrusted: false } as unknown as AzureIdentity);
      const token = await initAuth([['microsoft']]);

      const { res, error } = await authenticate(token, {
        method: 'microsoft',
        credentials: { idToken: 'ms-id-token', accessToken: 'ms-access' },
      });

      expect(error).to.be.undefined;
      expect(res.body?.message).to.equal('Fully authenticated');
      expect(activities.some((a) => a.loginMode === 'MICROSOFT OAUTH')).to.be.true;
    });

    it('refuses Microsoft when the token shares no usable identity, also for a policy saved as Azure AD', async () => {
      configService.getConfig.resolves({
        data: { clientId: 'az-client', tenantId: 'tenant-1' },
      });
      sinon.stub(azureAd, 'validateAzureAdUser').resolves({} as unknown as AzureClaims);
      sinon
        .stub(azureAd, 'microsoftAccountIdentity')
        .returns({ email: '', emailClaimTrusted: false } as unknown as AzureIdentity);
      const token = await initAuth([['azureAd']]);

      const { error } = await authenticate(token, {
        method: 'microsoft',
        credentials: { idToken: 'az-id-token' },
      });

      expect(error).to.be.instanceOf(UnauthorizedError);
      expect(error.message).to.equal(PROVIDER_SHARED_NO_EMAIL);
    });
  });

  describe('refreshing an access token', () => {
    const issuedAt = Math.floor(Date.now() / 1000) - 3600;

    function refreshReq(sst: number | null = issuedAt * 1000): AuthenticatedServiceRequest {
      // A token from before rotation (no family): the refresh adopts it (ADR-WEB-02 D9).
      return fakeRequest({
        tokenPayload: { userId: alice._id, orgId, iat: issuedAt, exp: issuedAt + 86_400, ...(sst === null ? {} : { sst }) },
        verifiedToken: `pre-rotation-refresh-${Math.random()}`,
        ip: '10.0.0.1',
      });
    }

    function stubLatestInvalidation(result: unknown) {
      const query = {
        sort: sinon.stub().returnsThis(),
        lean: sinon.stub().returnsThis(),
        exec:
          typeof result === 'function'
            ? sinon.stub().callsFake(result as () => Promise<unknown>)
            : sinon.stub().resolves(result),
      };
      return sinon
        .stub(UserActivities, 'findOne')
        .returns(query as unknown as ReturnType<typeof UserActivities.findOne>);
    }

    it('refuses a refresh token issued before the user signed out', async () => {
      stubLatestInvalidation({ createdAt: new Date(), activityType: 'LOGOUT' });
      const res = makeRes();
      const next = sinon.stub();

      await controller.getAccessTokenFromRefreshToken(refreshReq(), fakeResponse(res), next);

      expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError);
      expect(iamService.getUserById.called).to.be.false;
      expect(res.body).to.be.undefined;
    });

    it('refuses to refresh when the sign-out lookup fails: a server error, no token, no user lookup', async () => {
      stubLatestInvalidation(async () => {
        throw new Error('mongo timeout');
      });
      iamService.getUserById.resolves({ statusCode: 200, data: { ...alice } });
      credentialsByUser[alice._id] = credentialsDoc({ userId: alice._id, orgId });
      const res = makeRes();
      const next = sinon.stub();

      await controller.getAccessTokenFromRefreshToken(refreshReq(), fakeResponse(res), next);

      expect(next.firstCall.args[0]).to.be.instanceOf(Error);
      expect(next.firstCall.args[0].message).to.equal('mongo timeout');
      expect(next.firstCall.args[0]).to.not.be.instanceOf(UnauthorizedError);
      expect(res.body).to.be.undefined;
      expect(iamService.getUserById.called).to.be.false;
    });

    it('refuses a refresh token issued before the account was deleted, without a lookup', async () => {
      stubLatestInvalidation({ createdAt: new Date(), activityType: 'ACCOUNT DELETED' });
      const res = makeRes();
      const next = sinon.stub();

      await controller.getAccessTokenFromRefreshToken(refreshReq(), fakeResponse(res), next);

      expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError);
      expect(next.firstCall.args[0].message).to.equal(ACCOUNT_NO_LONGER_ACTIVE);
      expect(iamService.getUserById.called).to.be.false;
    });

    it('refuses a refresh token issued in the same second the account was deleted', async () => {
      stubLatestInvalidation({ createdAt: new Date(issuedAt * 1000 + 500), activityType: 'ACCOUNT DELETED' });
      const res = makeRes();
      const next = sinon.stub();

      await controller.getAccessTokenFromRefreshToken(refreshReq(), fakeResponse(res), next);

      expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError);
      expect(next.firstCall.args[0].message).to.equal(ACCOUNT_NO_LONGER_ACTIVE);
    });

    it('mints no token when the account is deleted while the refresh is running', async () => {
      // The first check sees nothing; the deletion lands before the token is minted.
      let checks = 0;
      stubLatestInvalidation(async () => {
        checks += 1;
        return checks === 1 ? null : { createdAt: new Date(), activityType: 'ACCOUNT DELETED' };
      });
      iamService.getUserById.resolves({ statusCode: 200, data: { ...alice } });
      credentialsByUser[alice._id] = credentialsDoc({ userId: alice._id, orgId });
      const res = makeRes();
      const next = sinon.stub();

      await controller.getAccessTokenFromRefreshToken(refreshReq(), fakeResponse(res), next);

      expect(checks).to.equal(2);
      expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError);
      expect(next.firstCall.args[0].message).to.equal(ACCOUNT_NO_LONGER_ACTIVE);
      expect(res.body).to.be.undefined;
    });

    // A session ends when anything that ends sessions has a time at or after its start: no allowance for any event.
    it('refuses a refresh token whose session began before a sign-out, however soon after the start it came', async () => {
      stubLatestInvalidation({ createdAt: new Date(issuedAt * 1000 + 1), activityType: 'LOGOUT' });
      const res = makeRes();
      const next = sinon.stub();

      await controller.getAccessTokenFromRefreshToken(refreshReq(), fakeResponse(res), next);

      expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError);
      expect(iamService.getUserById.called).to.be.false;
      expect(res.body).to.be.undefined;
    });

    it('refuses a refresh token that does not say when its session began, with no event at all', async () => {
      stubLatestInvalidation(null);
      const res = makeRes();
      const next = sinon.stub();

      await controller.getAccessTokenFromRefreshToken(refreshReq(null), fakeResponse(res), next);

      expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError);
      expect(iamService.getUserById.called).to.be.false;
    });

    it('lets a session that began after the sign-out through the session check', async () => {
      stubLatestInvalidation({ createdAt: new Date(issuedAt * 1000 + 500), activityType: 'LOGOUT' });

      await (controller as any).refuseIfSessionEnded(alice._id, orgId, issuedAt * 1000 + 501);
    });

    // The lookup goes through the real IAM client, so a deleted account reaches
    // the controller the way production sees it: an axios error for the 404.
    // The access token a refresh mints keeps the refresh token's session start, so a sign-out that lands while the refresh
    // runs still ends it: a fresh start would be later than the sign-out and the session would outlive it.
    it('the minted access token carries the refresh token session start, not the mint time', async () => {
      stubLatestInvalidation(null);
      iamService.getUserById.resolves({ statusCode: 200, data: { ...alice } });
      credentialsByUser[alice._id] = credentialsDoc({ userId: alice._id, orgId });
      const res = makeRes();
      const next = sinon.stub();
      await controller.getAccessTokenFromRefreshToken(refreshReq(), fakeResponse(res), next);
      expect(next.called, String(next.firstCall?.args[0])).to.be.false;
      const claims = jwt.decode(String(res.body?.accessToken)) as { sst?: number };
      expect(claims.sst).to.equal(issuedAt * 1000);
    });

    it('a refresh that fails while its access token is made leaves the refresh token in place, so it can be asked again', async () => {
      stubLatestInvalidation(null);
      iamService.getUserById.resolves({ statusCode: 200, data: { ...alice } });
      credentialsByUser[alice._id] = credentialsDoc({ userId: alice._id, orgId });
      const rotate = sinon.spy(
        (controller as unknown as { sessions: { rotate: (...args: unknown[]) => Promise<unknown> } }).sessions,
        'rotate',
      );
      const mint = sinon.stub(generateAuthTokenModule, 'generateAuthToken').rejects(new Error('store down'));
      const req = refreshReq();
      req.headers = { ...req.headers, 'x-pipeshub-refresh-rotation': '1' };
      const failed = makeRes();
      const next = sinon.stub();
      await controller.getAccessTokenFromRefreshToken(req, fakeResponse(failed), next);
      expect(next.firstCall.args[0].message).to.equal('store down');
      expect(rotate.called).to.be.false;

      mint.resolves('access');
      const res = makeRes();
      await controller.getAccessTokenFromRefreshToken(req, fakeResponse(res), sinon.stub());
      expect(rotate.calledOnce).to.be.true;
      expect(res.body?.accessToken).to.equal('access');
    });

    describe('when the account lookup is the real IAM client', () => {
      beforeEach(() => {
        const realIam = new IamService(
          ...([{ iamBackend: IAM_BACKEND }] as unknown as ConstructorParameters<typeof IamService>),
        );
        iamService.getUserById.callsFake((id: string, token: string) =>
          realIam.getUserById(id, token),
        );
        stubLatestInvalidation(null);
      });

      afterEach(() => {
        nock.cleanAll();
      });

      it('answers a deleted account with 401 and a plain message, not a server error', async () => {
        nock(IAM_BACKEND)
          .get(`/api/v1/users/internal/${alice._id}`)
          .reply(404, { error: { message: 'User not found' } });
        const res = makeRes();
        const next = sinon.stub();

        await controller.getAccessTokenFromRefreshToken(refreshReq(), fakeResponse(res), next);

        const error = next.firstCall.args[0];
        expect(error).to.be.instanceOf(UnauthorizedError);
        expect(error.message).to.equal(ACCOUNT_NO_LONGER_ACTIVE);
        expect(res.body).to.be.undefined;
      });

      it('answers a disabled account with the same 401', async () => {
        nock(IAM_BACKEND)
          .get(`/api/v1/users/internal/${alice._id}`)
          .reply(200, { ...alice, isDisabled: true });
        const res = makeRes();
        const next = sinon.stub();

        await controller.getAccessTokenFromRefreshToken(refreshReq(), fakeResponse(res), next);

        expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError);
        expect(next.firstCall.args[0].message).to.equal(ACCOUNT_NO_LONGER_ACTIVE);
      });

      it('turns an unreachable users service into a handled error', async () => {
        nock(IAM_BACKEND)
          .get(`/api/v1/users/internal/${alice._id}`)
          .replyWithError('connect ECONNREFUSED');
        const res = makeRes();
        const next = sinon.stub();

        await controller.getAccessTokenFromRefreshToken(refreshReq(), fakeResponse(res), next);

        const error = next.firstCall.args[0];
        expect(error).to.be.instanceOf(InternalServerError);
        expect(error.message).to.include('refresh your session');
        expect(error.message).to.not.include('ECONNREFUSED');
        // Logged once, by the error middleware, with the network error as the cause.
        expect((error as { cause?: Error }).cause?.name).to.equal('AxiosError');
        expect(logger.error.called).to.be.false;
      });
    });
  });

  describe('SEC-D-13: every sign-in attempt is counted by method and outcome, never by account', () => {
    const attempts = (outcome: string, method: string) =>
      sampleValue(AUTH_ATTEMPTS_METRIC, { outcome, method });

    it('a wrong password, an unknown email and a right password are each one attempt', async () => {
      await givePassword(alice);
      const before = {
        failed: await attempts('failure', 'password'),
        ok: await attempts('success', 'password'),
      };
      const wrong = await authenticate(await initAuth([['password']]), {
        method: 'password',
        credentials: { password: 'Wrong-Horse-9!' },
      });
      expect(wrong.error).to.be.instanceOf(BadRequestError);
      const stranger = await authenticate(await initAuth([['password']], 'nobody@acme.test'), {
        method: 'password',
        credentials: { password: PASSWORD },
      });
      expect(stranger.error).to.be.instanceOf(BadRequestError);
      const right = await authenticate(await initAuth([['password']]), {
        method: 'password',
        credentials: { password: PASSWORD },
      });
      expect(right.error).to.equal(undefined);
      expect(await attempts('failure', 'password')).to.equal(before.failed + 2);
      expect(await attempts('success', 'password')).to.equal(before.ok + 1);
    });

    it('a wrong code counts under otp, and a method the server does not know under other', async () => {
      await giveOtp(alice, '123456');
      const before = { otp: await attempts('failure', 'otp'), other: await attempts('failure', 'other') };
      const wrong = await authenticate(await initAuth([['otp']]), { method: 'otp', credentials: { otp: '654321' } });
      expect(wrong.error).to.be.instanceOf(UnauthorizedError);
      const odd = await authenticate(await initAuth([['otp']]), {
        method: 'password"} 1\npipeshub_auth_attempts_total{outcome="success',
        credentials: { otp: '123456' },
      });
      expect(odd.error).to.not.equal(undefined);
      expect(await attempts('failure', 'otp')).to.equal(before.otp + 1);
      expect(await attempts('failure', 'other')).to.equal(before.other + 1);
    });

    it('no series carries an email, a user, an org or a password, and the labels stay in their fixed sets', async () => {
      await givePassword(alice);
      await authenticate(await initAuth([['password']]), { method: 'password', credentials: { password: 'Wrong-1' } });
      const text = JSON.stringify(await samples(AUTH_ATTEMPTS_METRIC));
      for (const secret of [alice.email, alice._id, orgId, 'Wrong-1', PASSWORD]) {
        expect(text).to.not.include(secret);
      }
      for (const { labels } of await samples(AUTH_ATTEMPTS_METRIC)) {
        expect(Object.keys(labels).sort()).to.deep.equal(['method', 'outcome']);
        expect(['success', 'failure', 'error']).to.include(labels['outcome']);
      }
    });
  });

  describe('repeated wrong passwords lock the account', () => {
    async function tryPassword(password: string) {
      const token = await initAuth([['password']]);
      return authenticate(token, { method: 'password', credentials: { password } });
    }

    it('locks on the last allowed wrong password, warns the owner, and then refuses even the right password', async () => {
      await givePassword(alice);

      for (let attempt = 1; attempt < MAX_WRONG_CREDENTIAL_ATTEMPTS; attempt++) {
        const { error } = await tryPassword('wrong-guess');
        expect(error, `attempt ${attempt}`).to.be.instanceOf(BadRequestError);
        expect(error.message).to.equal(WRONG_EMAIL_OR_PASSWORD);
      }
      expect(mailService.sendMail.called).to.be.false;

      const last = await tryPassword('wrong-guess');
      expect(last.error.message).to.equal(WRONG_EMAIL_OR_PASSWORD);
      expect(credentialsByUser[alice._id]?.isBlocked).to.be.true;
      await settle();
      expect(mailService.sendMail.calledOnce).to.be.true;
      expect(mailService.sendMail.firstCall.args[0]).to.deep.include({
        emailTemplateType: 'suspiciousLoginAttempt',
        usersMails: [alice.email],
      });

      // While locked, even the right password is answered like a wrong one;
      // the owner learns about the lock from the email above.
      const rightPassword = await tryPassword(PASSWORD);
      expect(rightPassword.error).to.be.instanceOf(BadRequestError);
      expect(rightPassword.error.message).to.equal(WRONG_EMAIL_OR_PASSWORD);
      expect(rightPassword.res.body).to.be.undefined;
    });

    it('lets the owner back in once the lock has run out, and starts the count again', async () => {
      await givePassword(alice);
      Object.assign(credentialsByUser[alice._id] ?? {}, {
        isBlocked: true,
        wrongCredentialCount: MAX_WRONG_CREDENTIAL_ATTEMPTS,
        blockExpiresAt: new Date(Date.now() - 1000),
      });

      const { res, error } = await tryPassword(PASSWORD);

      expect(error).to.be.undefined;
      expect(res.body?.message).to.equal('Fully authenticated');
      expect(credentialsByUser[alice._id]).to.include({
        isBlocked: false,
        wrongCredentialCount: 0,
      });
    });
  });

  describe('accounts that must not get a session', () => {
    it('refuses a disabled account even with the right password', async () => {
      await givePassword(alice);
      disabledUserIds.add(alice._id);
      const token = await initAuth([['password']]);

      const { res, error } = await authenticate(token, {
        method: 'password',
        credentials: { password: PASSWORD },
      });

      expect(error).to.be.instanceOf(ForbiddenError);
      expect(error.message).to.equal(DISABLED_ACCOUNT_SIGN_IN_MESSAGE);
      expect(res.body).to.be.undefined;
    });

    it('answers an account with no password exactly like a wrong password', async () => {
      await givePassword(alice);
      const wrongToken = await initAuth([['password']]);
      const wrong = await authenticate(wrongToken, {
        method: 'password',
        credentials: { password: 'wrong-guess' },
      });
      const noPasswordToken = await initAuth([['password']], mallory.email);
      const noPassword = await authenticate(noPasswordToken, {
        method: 'password',
        credentials: { password: 'wrong-guess' },
      });

      expect(noPassword.error).to.be.instanceOf(BadRequestError);
      expect(noPassword.error.message).to.equal(wrong.error.message);
      expect(noPassword.error.statusCode).to.equal(wrong.error.statusCode);
    });
  });

  describe('CAPTCHA', () => {
    let cloudflare: sinon.SinonStub;
    beforeEach(() => {
      process.env.TURNSTILE_SECRET_KEY = 'turnstile-secret';
      cloudflare = sinon.stub(axios, 'post').resolves({ data: { success: false } });
    });
    afterEach(() => {
      delete process.env.TURNSTILE_SECRET_KEY;
    });

    it('refuses password sign-in before checking the password when Cloudflare rejects the challenge', async () => {
      await givePassword(alice);
      const token = await initAuth([['password']]);
      const credentialLookups = (UserCredentials.findOne as sinon.SinonStub).callCount;

      const { error } = await authenticate(token, {
        method: 'password',
        credentials: { password: PASSWORD },
        'cf-turnstile-response': 'bot-answer',
      });

      expect(error).to.be.instanceOf(UnauthorizedError);
      expect(error.message).to.match(/CAPTCHA/);
      expect(cloudflare.firstCall.args[1]).to.include({
        secret: 'turnstile-secret',
        response: 'bot-answer',
      });
      expect((UserCredentials.findOne as sinon.SinonStub).callCount).to.equal(credentialLookups);
    });

    it('sends no reset email when Cloudflare rejects the forgot-password challenge', async () => {
      const res = makeRes();
      const next = sinon.stub();

      await controller.forgotPasswordEmail(
        fakeRequest({ body: { email: alice.email, 'cf-turnstile-response': 'bot' }, ip: '1.1.1.1' }),
        fakeResponse(res),
        next,
      );

      expect(next.firstCall.args[0]).to.be.instanceOf(UnauthorizedError);
      expect(iamService.getUserByEmail.called).to.be.false;
      expect(mailService.sendMail.called).to.be.false;
    });

    it('does not change the password when Cloudflare rejects the reset challenge', async () => {
      await givePassword(alice);
      const before = credentialsByUser[alice._id]?.hashedPassword;
      const res = makeRes();
      const next = sinon.stub();

      await controller.resetPassword(
        fakeRequest({
          body: { currentPassword: PASSWORD, newPassword: 'Brand-New-Pass-7!' },
          user: { userId: alice._id, orgId },
          ip: '1.1.1.1',
        }),
        fakeResponse(res),
        next,
      );

      // The caller is signed in, so the refusal is about the form, not the session: no 401.
      expect(next.firstCall.args[0]).to.be.instanceOf(BadRequestError);
      expect(next.firstCall.args[0]).to.not.be.instanceOf(UnauthorizedError);
      expect(credentialsByUser[alice._id]?.hashedPassword).to.equal(before);
    });
  });

  describe('forgot password never reveals whether an account exists', () => {
    async function forgot(email: string) {
      const res = makeRes();
      const next = sinon.stub();
      await controller.forgotPasswordEmail(
        fakeRequest({ body: { email }, ip: '1.1.1.1' }),
        fakeResponse(res),
        next,
      );
      return { res, next };
    }

    it('gives a known and an unknown email the same answer, and mails only the known one', async () => {
      const known = await forgot(alice.email);
      const unknown = await forgot('nobody@acme.test');

      expect(known.next.called || unknown.next.called).to.be.false;
      expect(known.res.statusCode).to.equal(200);
      expect(unknown.res.statusCode).to.equal(200);
      expect(unknown.res.body).to.deep.equal(known.res.body);
      expect(mailService.sendMail.calledOnce).to.be.true;
      expect(mailService.sendMail.firstCall.args[0].usersMails).to.deep.equal([alice.email]);
    });

    it('gives the same answer when looking the account up fails', async () => {
      const known = await forgot(alice.email);
      iamService.getUserByEmail.rejects(new Error('iam down'));

      const failed = await forgot(alice.email);

      expect(failed.res.statusCode).to.equal(200);
      expect(failed.res.body).to.deep.equal(known.res.body);
    });
  });

  describe('resetting a password while signed in', () => {
    it('refuses to issue a new token when the account is gone after the change', async () => {
      await givePassword(alice);
      // Nothing has ended this session (the check that it has not is the point of the tests in logout.revocation.test.ts).
      sinon.stub(UserActivities, 'findOne').returns({ sort: sinon.stub().returnsThis(), lean: sinon.stub().returnsThis(), exec: sinon.stub().resolves(null) } as never);
      iamService.getUserById.resolves({ statusCode: 404, data: null });
      const res = makeRes();
      const next = sinon.stub();

      await controller.resetPassword(
        fakeRequest({
          body: { currentPassword: PASSWORD, newPassword: 'Brand-New-Pass-7!' },
          user: { userId: alice._id, orgId, sst: Date.now() - 60_000 },
          ip: '1.1.1.1',
        }),
        fakeResponse(res),
        next,
      );

      expect(next.firstCall.args[0]).to.be.instanceOf(NotFoundError);
      expect(next.firstCall.args[0].message).to.equal(SESSION_NO_LONGER_VALID);
      expect(res.body).to.be.undefined;
    });
  });

  describe('asking for a sign-in code', () => {
    it('answers with a plain retry message and stores no code when the account lookup fails', async () => {
      iamService.getUserByEmail.resolves({ statusCode: 503, data: 'unavailable' });
      const create = sinon.stub(UserCredentials, 'create');

      let caught: unknown;
      try {
        await controller.getLoginOtp(
          fakeRequest({ body: { email: alice.email }, ip: '1.1.1.1' }),
          fakeResponse(makeRes()),
        );
      } catch (e) {
        caught = e;
      }

      expect(caught).to.be.instanceOf(InternalServerError);
      expect((caught as Error).message).to.equal(OTP_SEND_FAILED);
      expect(create.called).to.be.false;
      expect(mailService.sendMail.called).to.be.false;
    });

  });

  // The account lookup goes through the real IAM client, so an unknown email
  // reaches the controller in the exact shape production sees; only the users
  // service behind it is faked.
  describe('an unknown email looks the same as a real account', () => {
    const stranger = 'nobody@acme.test';
    let bcryptCompare: sinon.SinonSpy;
    let bcryptHash: sinon.SinonSpy;

    beforeEach(() => {
      const realIam = new IamService(
        ...([{ iamBackend: IAM_BACKEND }] as unknown as ConstructorParameters<typeof IamService>),
      );
      iamService.getUserByEmail.callsFake((email: string, token: string) =>
        realIam.getUserByEmail(email, token),
      );
      nock(IAM_BACKEND)
        .persist()
        .get('/api/v1/users/email/exists')
        .reply((_uri, body) => {
          const { email } = (typeof body === 'string' ? JSON.parse(body) : body) as { email: string };
          const user = directory[email.toLowerCase()];
          return [200, user ? [{ ...user }] : []];
        });
      bcryptCompare = sinon.spy(bcrypt, 'compare');
      bcryptHash = sinon.spy(bcrypt, 'hash');
    });

    afterEach(() => {
      nock.cleanAll();
    });

    async function signIn(email: string, body: Record<string, unknown>, steps: string[][]) {
      const token = await initAuth(steps, email);
      const comparesBefore = bcryptCompare.callCount;
      const attempt = await authenticate(token, { email, ...body });
      return { ...attempt, compares: bcryptCompare.callCount - comparesBefore };
    }

    it('answers a sign-in code request the same way, and mails only the real account', async () => {
      const create = sinon.stub(UserCredentials, 'create').callsFake((() =>
        Promise.resolve({})) as unknown as typeof UserCredentials.create);

      async function requestCode(email: string) {
        const res = makeRes();
        const hashesBefore = bcryptHash.callCount;
        await controller.getLoginOtp(fakeRequest({ body: { email }, ip: '1.1.1.1' }), fakeResponse(res));
        return { res, hashes: bcryptHash.callCount - hashesBefore };
      }
      const known = await requestCode(alice.email);
      const unknown = await requestCode(stranger);

      expect(unknown.res.statusCode).to.equal(200);
      expect(known.res.statusCode).to.equal(200);
      expect(unknown.res.body).to.equal(SIGN_IN_CODE_REQUESTED);
      expect(known.res.body).to.equal(SIGN_IN_CODE_REQUESTED);
      expect(unknown.hashes).to.equal(known.hashes);
      expect(mailService.sendMail.calledOnce).to.be.true;
      expect(mailService.sendMail.firstCall.args[0].usersMails).to.deep.equal([alice.email]);
      expect(create.calledOnce).to.be.true;
      expect(create.firstCall.args[0]).to.include({ userId: alice._id });
    });

    it('refuses an unknown email exactly like a wrong password, after the same password check', async () => {
      await givePassword(alice);
      const password = { method: 'password', credentials: { password: 'wrong-guess' } };

      const wrong = await signIn(alice.email, password, [['password']]);
      const unknown = await signIn(stranger, password, [['password']]);

      expect(wrong.error).to.be.instanceOf(BadRequestError);
      expect(wrong.error.message).to.equal(WRONG_EMAIL_OR_PASSWORD);
      expect(unknown.error).to.be.instanceOf(BadRequestError);
      expect(unknown.error.message).to.equal(wrong.error.message);
      expect(unknown.error.statusCode).to.equal(wrong.error.statusCode);
      expect(unknown.compares).to.equal(1);
      expect(wrong.compares).to.equal(1);
      expect(unknown.res.body).to.be.undefined;
    });

    function lock(user: DirectoryUser) {
      Object.assign(credentialsByUser[user._id] ?? {}, {
        isBlocked: true,
        wrongCredentialCount: MAX_WRONG_CREDENTIAL_ATTEMPTS,
        blockExpiresAt: new Date(Date.now() + 60 * 60 * 1000),
      });
    }

    it('refuses the attempt that locks an account like an unknown email, even when the lock email fails to send', async () => {
      await givePassword(alice);
      await giveOtp(mallory, '482913');
      Object.assign(credentialsByUser[alice._id] ?? {}, { wrongCredentialCount: MAX_WRONG_CREDENTIAL_ATTEMPTS - 1 });
      Object.assign(credentialsByUser[mallory._id] ?? {}, { wrongCredentialCount: MAX_WRONG_CREDENTIAL_ATTEMPTS - 1 });
      mailService.sendMail.rejects(new Error('mail service unreachable'));

      const lockingPassword = await signIn(alice.email, { method: 'password', credentials: { password: 'wrong-guess' } }, [['password']]);
      const unknownPassword = await signIn(stranger, { method: 'password', credentials: { password: 'wrong-guess' } }, [['password']]);
      const lockingCode = await signIn(mallory.email, { method: 'otp', credentials: { otp: '111111' } }, [['otp']]);
      const unknownCode = await signIn(stranger, { method: 'otp', credentials: { otp: '111111' } }, [['otp']]);
      await settle();

      expect(credentialsByUser[alice._id]?.isBlocked).to.be.true;
      expect(credentialsByUser[mallory._id]?.isBlocked).to.be.true;
      expect(mailService.sendMail.callCount).to.equal(2);
      expect(lockingPassword.error).to.be.instanceOf(BadRequestError);
      expect(lockingPassword.error.message).to.equal(WRONG_EMAIL_OR_PASSWORD);
      expect(lockingPassword.error.statusCode).to.equal(unknownPassword.error.statusCode);
      expect(lockingCode.error).to.be.instanceOf(UnauthorizedError);
      expect(lockingCode.error.message).to.equal(WRONG_SIGN_IN_CODE);
      expect(lockingCode.error.statusCode).to.equal(unknownCode.error.statusCode);
    });

    it('answers a real account\'s code request once the code is stored, without waiting for the email to go out', async () => {
      let finishWrite: () => void = () => undefined;
      const written = new Promise<void>((resolve) => {
        finishWrite = resolve;
      });
      let writeStarted: () => void = () => undefined;
      const writing = new Promise<void>((resolve) => {
        writeStarted = resolve;
      });
      const create = sinon.stub(UserCredentials, 'create').callsFake((() => {
        writeStarted();
        return written.then(() => ({}));
      }) as unknown as typeof UserCredentials.create);
      // The email never goes out: an answer that waited for it would never come, and the test would time out.
      mailService.sendMail.returns(new Promise(() => undefined));

      const unknownRes = makeRes();
      await controller.getLoginOtp(fakeRequest({ body: { email: stranger }, ip: '1.1.1.1' }), fakeResponse(unknownRes));

      const knownRes = makeRes();
      let knownAnswered = false;
      const knownRequest = controller
        .getLoginOtp(fakeRequest({ body: { email: alice.email }, ip: '1.1.1.1' }), fakeResponse(knownRes))
        .then(() => {
          knownAnswered = true;
        });
      await writing;
      await settle();

      // The code is being stored: no answer and no email yet.
      expect(create.calledOnce, 'code write started').to.be.true;
      expect(knownAnswered, 'answered before the code was stored').to.be.false;
      expect(knownRes.body).to.be.undefined;
      expect(mailService.sendMail.called, 'emailed before the code was stored').to.be.false;

      finishWrite();
      await knownRequest;

      // Stored, so the answer comes while the email is still sending.
      expect(knownRes.statusCode).to.equal(200);
      expect(knownRes.body).to.equal(unknownRes.body);
      expect(mailService.sendMail.calledOnce).to.be.true;
      expect(mailService.sendMail.firstCall.args[0].usersMails).to.deep.equal([alice.email]);
      const stored = create.firstCall.args[0] as { userId?: string; hashedOTP?: unknown };
      expect(stored.userId).to.equal(alice._id);
      expect(stored.hashedOTP).to.be.a('string');
    });

    it('does the same hashing work for a code request from a locked account as from an unknown email', async () => {
      await givePassword(alice);
      lock(alice);

      async function hashesFor(email: string) {
        const before = bcryptHash.callCount;
        await controller.getLoginOtp(fakeRequest({ body: { email }, ip: '1.1.1.1' }), fakeResponse(makeRes()));
        return bcryptHash.callCount - before;
      }

      expect(await hashesFor(stranger)).to.equal(1);
      expect(await hashesFor(alice.email)).to.equal(1);
      expect(mailService.sendMail.called).to.be.false;
    });

    it('answers a code request for a locked account, or one whose email fails to send, like an unknown email', async () => {
      await givePassword(alice);
      lock(alice);
      sinon.stub(UserCredentials, 'create').callsFake((() =>
        Promise.resolve({})) as unknown as typeof UserCredentials.create);
      mailService.sendMail.resolves({ statusCode: 500, data: 'smtp down' });

      async function requestCode(email: string) {
        const res = makeRes();
        await controller.getLoginOtp(fakeRequest({ body: { email }, ip: '1.1.1.1' }), fakeResponse(res));
        return res;
      }
      const unknown = await requestCode(stranger);
      const locked = await requestCode(alice.email);
      const sendFailed = await requestCode(mallory.email);

      for (const res of [unknown, locked, sendFailed]) {
        expect(res.statusCode).to.equal(200);
        expect(res.body).to.equal(SIGN_IN_CODE_REQUESTED);
      }
      expect(mailService.sendMail.callCount).to.equal(1);
      expect(mailService.sendMail.firstCall.args[0].usersMails).to.deep.equal([mallory.email]);
    });

    it('refuses a locked account exactly like an unknown email, even with the right password or code, after one password check', async () => {
      await givePassword(alice);
      await giveOtp(alice, '482913');
      lock(alice);

      const lockedPassword = await signIn(alice.email, { method: 'password', credentials: { password: PASSWORD } }, [['password']]);
      const unknownPassword = await signIn(stranger, { method: 'password', credentials: { password: PASSWORD } }, [['password']]);
      const lockedCode = await signIn(alice.email, { method: 'otp', credentials: { otp: '482913' } }, [['otp']]);
      const unknownCode = await signIn(stranger, { method: 'otp', credentials: { otp: '482913' } }, [['otp']]);

      expect(lockedPassword.error).to.be.instanceOf(BadRequestError);
      expect(lockedPassword.error.message).to.equal(unknownPassword.error.message);
      expect(lockedPassword.error.statusCode).to.equal(unknownPassword.error.statusCode);
      expect(lockedCode.error).to.be.instanceOf(UnauthorizedError);
      expect(lockedCode.error.message).to.equal(unknownCode.error.message);
      expect(lockedCode.error.statusCode).to.equal(unknownCode.error.statusCode);
      for (const attempt of [lockedPassword, unknownPassword, lockedCode, unknownCode]) {
        expect(attempt.compares).to.equal(1);
        expect(attempt.res.body).to.be.undefined;
      }
    });

    it('refuses an expired code exactly like an unknown email, after one code check', async () => {
      await giveOtp(alice, '482913');
      Object.assign(credentialsByUser[alice._id] ?? {}, { otpValidity: Date.now() - 1000 });
      const code = { method: 'otp', credentials: { otp: '482913' } };

      const expired = await signIn(alice.email, code, [['otp']]);
      const unknown = await signIn(stranger, code, [['otp']]);

      expect(expired.error).to.be.instanceOf(UnauthorizedError);
      expect(expired.error.message).to.equal(WRONG_SIGN_IN_CODE);
      expect(expired.error.message).to.equal(unknown.error.message);
      expect(expired.error.statusCode).to.equal(unknown.error.statusCode);
      expect(expired.compares).to.equal(1);
      expect(unknown.compares).to.equal(1);
    });

    it('refuses a password sign-in with no password in it the same way for a real and an unknown email', async () => {
      await givePassword(alice);

      for (const credentials of [{}, 'not-an-object']) {
        const known = await signIn(alice.email, { method: 'password', credentials }, [['password']]);
        const unknown = await signIn(stranger, { method: 'password', credentials }, [['password']]);

        for (const attempt of [known, unknown]) {
          expect(attempt.error, JSON.stringify(credentials)).to.be.instanceOf(BadRequestError);
          expect(attempt.error.message).to.equal(WRONG_EMAIL_OR_PASSWORD);
          expect(attempt.compares).to.equal(1);
        }
      }
    });

    it('refuses an unknown email exactly like a wrong sign-in code, and so does an account with no code requested', async () => {
      await giveOtp(alice, '482913');
      const code = { method: 'otp', credentials: { otp: '111111' } };

      const wrong = await signIn(alice.email, code, [['otp']]);
      const unknown = await signIn(stranger, code, [['otp']]);
      const neverRequested = await signIn(mallory.email, code, [['otp']]);

      expect(wrong.error).to.be.instanceOf(UnauthorizedError);
      expect(wrong.error.message).to.equal(WRONG_SIGN_IN_CODE);
      for (const other of [unknown, neverRequested]) {
        expect(other.error).to.be.instanceOf(UnauthorizedError);
        expect(other.error.message).to.equal(wrong.error.message);
        expect(other.error.statusCode).to.equal(wrong.error.statusCode);
        expect(other.compares).to.equal(1);
      }
      expect(wrong.compares).to.equal(1);
    });
  });

  describe('email mismatch on Google second check', () => {
    it("refuses a Google token for someone else when checking Alice's account directly", async () => {
      configService.getConfig.resolves({ data: { clientId: 'google-client' } });
      googleSignsInAs(mallory.email);

      let caught: unknown;
      try {
        await controller.authenticateWithGoogle({ ...alice }, 'token', '10.0.0.1');
      } catch (e) {
        caught = e;
      }

      expect(caught).to.be.instanceOf(BadRequestError);
      expect((caught as Error).message).to.equal(EMAIL_MISMATCH);
    });
  });
});
