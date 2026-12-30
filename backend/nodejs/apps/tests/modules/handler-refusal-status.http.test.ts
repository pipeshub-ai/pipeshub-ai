/**
 * A 401 means "the credential this request carries is not good": every client refreshes or drops its token on it.
 * A handler behind `authenticate` has already accepted that credential, so its refusals must use another status.
 *
 * Served the way app.ts mounts the routers, with the real routers, controllers, `AuthMiddleware` + `AuthTokenService`
 * (real JWTs), auth limiter and `ErrorMiddleware`. Faked: the repositories (in memory), IAM, the config manager (nock)
 * and the admin lookup. The change-password field refusals are pinned in userAccount.error-class.http.test.ts.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import express from 'express';
import jwt from 'jsonwebtoken';
import bcrypt from 'bcryptjs';
import nock from 'nock';
import mongoose from 'mongoose';
import type { AddressInfo } from 'net';
import type { Server } from 'http';
import { Container } from 'inversify';
import { createUserAccountRouter } from '../../src/modules/auth/routes/userAccount.routes';
import { UserAccountController } from '../../src/modules/auth/controller/userAccount.controller';
import { createUserRouter } from '../../src/modules/user_management/routes/users.routes';
import { UserController } from '../../src/modules/user_management/controller/users.controller';
import { createConfigurationManagerRouter } from '../../src/modules/configuration_manager/routes/cm_routes';
import { AuthMiddleware } from '../../src/libs/middlewares/auth.middleware';
import { AuthTokenService } from '../../src/libs/services/authtoken.service';
import { ErrorMiddleware } from '../../src/libs/middlewares/error.middleware';
import { requestContextMiddleware } from '../../src/libs/middlewares/request.context';
import { Logger } from '../../src/libs/services/logger.service';
import { generateAuthToken } from '../../src/modules/auth/utils/generateAuthToken';
import * as credentialRepo from '../../src/libs/repositories/credential';
import * as activityRepo from '../../src/libs/repositories/activity';
import * as orgRepo from '../../src/libs/repositories/org';
import * as userRepo from '../../src/libs/repositories/user';
import * as userAdminService from '../../src/modules/user_management/services/user-admin.service';
import { setSlackUserLinkRepository } from '../../src/libs/repositories/slack-user-link';
import { registerUpstreams } from '../../src/libs/http/upstream-call';
import { registerAppUpstreams } from '../../src/modules/tokens_manager/config/config';
import { CONTROL_PLANE_DEPLOYMENT_REVISION, CONTROL_PLANE_TRANSACTION } from '../../src/modules/agent-harness/composition';
import { testControlPlane } from './control-plane/support/in-memory';
import { InMemoryHeadRevisions } from './control-plane/support/head-revisions-contract';

const JWT_SECRET = 'refusal-jwt-secret-0123456789abcdef';
const SCOPED_SECRET = 'refusal-scoped-secret-0123456789ab';
const CM = 'http://cm.refusal.test';
const PASSWORD = 'Correct-Horse-9!';
const oid = () => new mongoose.Types.ObjectId().toHexString();
const ORG = oid();
const ada = { _id: oid(), orgId: ORG, email: 'ada@acme.test', fullName: 'Ada Admin', role: 'admin', hasLoggedIn: true, isDeleted: false, kind: 'user' };
const mia = { _id: oid(), orgId: ORG, email: 'mia@acme.test', fullName: 'Mia Invited', role: 'member', hasLoggedIn: false, isDeleted: false, kind: 'user' };
const UNKNOWN_TARGET = oid();
const IDENTITY_LINKS = '/api/v1/configurationManager/slack-bot/identity-links';
const SOLE_ORG_ONLY = 'Slack access is limited to single-organization deployments on this edition';

interface Answer { status: number; body: any }

describe('a handler behind authenticate answers 401 only for the caller\'s own bearer', function () {
  this.timeout(20000);

  let server: Server | undefined;
  let base: string;
  let liveOrgs: number;
  let middlewareLines: sinon.SinonStub[];

  beforeEach(async () => {
    const hashed = await bcrypt.hash(PASSWORD, 4);
    liveOrgs = 1;
    const users = [ada, mia];
    sinon.stub(userRepo, 'getUserRepository').returns({
      getLiveById: async (id: string) => users.find((u) => u._id === id) ?? null,
      getAccountState: async (id: string) => (users.some((u) => u._id === id) ? { kind: 'user', isDisabled: false } : null),
      getForEdit: async (o: string, id: string) => users.find((u) => u._id === id && u.orgId === o) ?? null,
    } as never);
    sinon.stub(activityRepo, 'getActivityRepository').returns({
      latestSessionEnding: async () => null,
      latestPasswordChange: async () => null,
      record: async () => undefined,
    } as never);
    sinon.stub(credentialRepo, 'getCredentialRepository').returns({
      find: async (userId: string) =>
        userId === ada._id ? { userId, orgId: ORG, hashedPassword: hashed, isBlocked: false, wrongCredentialCount: 0, blockExpiresAt: null } : null,
      reserveAttempt: async (userId: string) => ({ userId, orgId: ORG, hashedPassword: hashed, isBlocked: false, wrongCredentialCount: 1, blockExpiresAt: null }),
      savePassword: async () => undefined,
    } as never);
    sinon.stub(orgRepo, 'getOrgRepository').returns({
      getLive: async (o: string) => (o === ORG ? { _id: ORG, registeredName: 'Acme Ltd', shortName: 'Acme', accountType: 'business', isDeleted: false } : null),
      liveSummary: async () => ({ count: liveOrgs, oldestId: liveOrgs > 0 ? ORG : null }),
      isActive: async (o: string) => o === ORG,
    } as never);
    sinon.stub(userAdminService, 'isUserOrgAdmin').resolves(true);
    setSlackUserLinkRepository({ listForOrg: async () => [] } as never);
    nock(CM).persist().get(/smtpConfig/).reply(200, { host: 'smtp.acme.test', port: 25, fromEmail: 'noreply@acme.test' });
    const middlewareLogger = (ErrorMiddleware as unknown as { logger: Logger }).logger;
    middlewareLines = (['error', 'warn', 'info'] as const).map((level) => sinon.stub(middlewareLogger, level));
  });

  afterEach(async () => {
    if (server) {
      server.closeAllConnections();
      await new Promise((resolve) => server!.close(resolve));
    }
    server = undefined;
    sinon.restore();
    setSlackUserLinkRepository();
    registerUpstreams({});
    nock.cleanAll();
  });

  /** The one `http.request.error` line the error middleware wrote for the failed request. */
  const failureLine = (): Record<string, unknown> => {
    const lines = middlewareLines.flatMap((stub) => stub.getCalls()).filter((c) => c.args[0] === 'http.request.error');
    expect(lines, 'one failure line').to.have.length(1);
    return lines[0]!.args[1] as Record<string, unknown>;
  };

  async function serve(maxAuthRequestsPerMinute = 10000): Promise<void> {
    const config: Record<string, unknown> = {
      jwtSecret: JWT_SECRET, scopedJwtSecret: SCOPED_SECRET, cmBackend: CM, communicationBackend: 'http://comm.refusal.test',
      connectorBackend: 'http://connector.refusal.test', iamBackend: 'http://iam.refusal.test', frontendUrl: 'http://app.refusal.test',
      maxAuthRequestsPerMinute, rsAvailable: 'false', storage: { storageType: 'local', endpoint: 'http://storage.refusal.test' },
    };
    registerAppUpstreams(config as never);
    const logger = sinon.createStubInstance(Logger) as unknown as Logger;
    const auth = new AuthMiddleware(logger, new AuthTokenService(JWT_SECRET, SCOPED_SECRET));
    const iam = { getUserById: async (id: string) => ({ statusCode: 200, data: id === ada._id ? { ...ada } : null }) };
    const events = { start: async () => undefined, stop: async () => undefined, publishEvent: async () => undefined };
    const mailService = { sendMail: async () => ({ statusCode: 200, data: 'sent' }) };
    const authService = { passwordMethodEnabled: async () => ({ statusCode: 200, data: { isPasswordAuthEnabled: true } }) };
    const container = new Container();
    container.bind('Logger').toConstantValue(logger);
    container.bind('AppConfig').toConstantValue(config);
    container.bind('AuthMiddleware').toConstantValue(auth);
    container.bind('MailService').toConstantValue(mailService);
    container.bind('AuthService').toConstantValue(authService);
    container.bind('UserAccountController').toConstantValue(new UserAccountController(
      ...([config, iam, mailService, {}, {}, logger, {}, events] as unknown as ConstructorParameters<typeof UserAccountController>),
    ));
    container.bind('UserController').toConstantValue(new UserController(
      ...([config, mailService, authService, logger, events, events] as unknown as ConstructorParameters<typeof UserController>),
    ));
    container.bind('KeyValueStoreService').toConstantValue({});
    container.bind('EntitiesEventProducer').toConstantValue(events);
    container.bind('AiConfigEventProducer').toConstantValue(events);
    container.bind('SyncEventProducer').toConstantValue(events);
    container.bind('ConfigService').toConstantValue({});
    container.bind(CONTROL_PLANE_TRANSACTION).toConstantValue(testControlPlane());
    container.bind(CONTROL_PLANE_DEPLOYMENT_REVISION).toConstantValue(new InMemoryHeadRevisions());
    const app = express();
    app.use(requestContextMiddleware);
    app.use(express.json());
    app.use('/api/v1/userAccount', createUserAccountRouter(container));
    app.use('/api/v1/users', createUserRouter(container));
    app.use('/api/v1/configurationManager', createConfigurationManagerRouter(container));
    app.use(ErrorMiddleware.handleError());
    server = await new Promise<Server>((resolve) => { const s = app.listen(0, '127.0.0.1', () => resolve(s)); });
    base = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
  }

  async function call(method: string, path: string, authorization: string | undefined, body?: unknown): Promise<Answer> {
    const res = await fetch(`${base}${path}`, {
      method,
      headers: { 'content-type': 'application/json', ...(authorization ? { authorization } : {}) },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: AbortSignal.timeout(8000),
    });
    const text = await res.text();
    return { status: res.status, body: text ? JSON.parse(text) : undefined };
  }

  const refusal = (answer: Answer) => ({ status: answer.status, code: answer.body?.error?.code, message: answer.body?.error?.message });
  const bearer = async (): Promise<string> => `Bearer ${await generateAuthToken(ada, JWT_SECRET)}`;
  const expiredBearer = (): string =>
    `Bearer ${jwt.sign({ userId: ada._id, orgId: ORG, email: ada.email, role: 'admin' }, JWT_SECRET, { expiresIn: -60 })}`;
  const changePassword = async (authorization: string | undefined, currentPassword: string) =>
    call('POST', '/api/v1/userAccount/password/reset', authorization, { currentPassword, newPassword: 'Brand-New-Pass-7?' });
  const resendInvite = async (id: string, authorization: string | undefined) =>
    call('POST', `/api/v1/users/${id}/resend-invite`, authorization);

  describe('change password (signed in)', () => {
    it('an expired bearer is still 401, and the current password is never compared', async () => {
      const compare = sinon.spy(bcrypt, 'compare');
      await serve();
      expect((await changePassword(expiredBearer(), 'Not-It-1!')).status).to.equal(401);
      expect(compare.called).to.equal(false);
    });

    it('wrong current passwords still count toward the per-account auth limiter', async () => {
      await serve(2);
      const auth = await bearer();
      const statuses = [];
      for (let i = 0; i < 3; i += 1) statuses.push((await changePassword(auth, 'Not-It-1!')).status);
      expect(statuses).to.deep.equal([400, 400, 429]);
    });
  });

  describe('resend invite', () => {
    it('a target outside the caller\'s org is 404 "User not found", logged as not_found', async () => {
      await serve();
      const answer = await resendInvite(UNKNOWN_TARGET, await bearer());
      expect(refusal(answer)).to.deep.equal({ status: 404, code: 'HTTP_NOT_FOUND', message: 'User not found' });
      expect(failureLine()).to.include({ status: 404, error_class: 'not_found' });
    });

    it('a pending user is re-invited', async () => {
      await serve();
      expect((await resendInvite(mia._id, await bearer())).status).to.equal(200);
    });

    it('an expired bearer is still 401', async () => {
      await serve();
      expect((await resendInvite(UNKNOWN_TARGET, expiredBearer())).status).to.equal(401);
    });
  });

  describe('Slack identity links: this edition serves one org', () => {
    it('a deployment with several orgs is 403 with the edition sentence, logged as forbidden', async () => {
      liveOrgs = 2;
      await serve();
      const answer = await call('GET', IDENTITY_LINKS, await bearer());
      expect(refusal(answer)).to.deep.equal({ status: 403, code: 'HTTP_FORBIDDEN', message: SOLE_ORG_ONLY });
      expect(failureLine()).to.include({ status: 403, error_class: 'forbidden' });
    });

    it('one org lists the links', async () => {
      await serve();
      const answer = await call('GET', IDENTITY_LINKS, await bearer());
      expect({ status: answer.status, body: answer.body }).to.deep.equal({ status: 200, body: { links: [] } });
    });

    it('no org at all stays 404 "Organization not found"', async () => {
      liveOrgs = 0;
      await serve();
      expect(refusal(await call('GET', IDENTITY_LINKS, await bearer()))).to.deep.equal({
        status: 404,
        code: 'HTTP_NOT_FOUND',
        message: 'Organization not found',
      });
    });
  });
});
