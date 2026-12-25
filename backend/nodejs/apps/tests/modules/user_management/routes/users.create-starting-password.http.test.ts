/// <reference types="mocha" />
// POST /users over HTTP behind the real AuthMiddleware, ValidationMiddleware and ErrorMiddleware. Validation replaces the body
// with the parsed one, so a field the route's schema leaves out never reaches the controller: a test of the controller alone
// cannot see that. The controller here runs the shared create path's first steps (prepareStartingPassword and
// resolveOptionalUserRole) on what it receives.
import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import express from 'express';
import bcrypt from 'bcryptjs';
import type { NextFunction, Request, Response } from 'express';
import type { AddressInfo } from 'net';
import type { Server } from 'http';
import jwt from 'jsonwebtoken';
import type { Container } from 'inversify';
import { createUserRouter } from '../../../../src/modules/user_management/routes/users.routes';
import { AuthMiddleware } from '../../../../src/libs/middlewares/auth.middleware';
import { AuthTokenService } from '../../../../src/libs/services/authtoken.service';
import { OAuthTokenService } from '../../../../src/modules/oauth_provider/services/oauth_token.service';
import { ErrorMiddleware } from '../../../../src/libs/middlewares/error.middleware';
import { Users } from '../../../../src/modules/user_management/schema/users.schema';
import { Org } from '../../../../src/modules/user_management/schema/org.schema';
import { UserActivities } from '../../../../src/modules/auth/schema/userActivities.schema';
import * as userAdminService from '../../../../src/modules/user_management/services/user-admin.service';
import { prepareStartingPassword } from '../../../../src/modules/user_management/services/starting-password.service';
import { DEMO_ACCOUNT_DOMAIN } from '../../../../src/modules/user_management/services/demo-accounts.service';
import type { Logger } from '../../../../src/libs/services/logger.service';

const JWT_SECRET = 'users-create-jwt-secret-0123456789abcdefgh';
const SCOPED_SECRET = 'users-create-scoped-secret-0123456789abcd';
const ISSUER = 'https://users-create.invalid';
const ADMIN = '64b000000000000000000001';
const ORG = '64b0000000000000000000a1';
const DEMO = `alice@${DEMO_ACCOUNT_DOMAIN}`;
const STRONG = 'Str0ng!Passw0rd';
const now = () => Math.floor(Date.now() / 1000);

const chain = (result: unknown) => {
  const c: Record<string, unknown> = {};
  c.select = () => c;
  c.lean = () => c;
  c.sort = () => c;
  c.exec = async () => result;
  c.then = (ok: (v: unknown) => unknown, ko: (e: unknown) => unknown) => Promise.resolve(result).then(ok, ko);
  return c;
};
const session = (userId: string) =>
  jwt.sign({ userId, orgId: ORG, email: `${userId}@example.invalid`, role: 'admin', iat: now() - 3600, sst: (now() - 3600) * 1000 }, JWT_SECRET, { expiresIn: '3h' });

describe('POST /users over HTTP: a starting password and a role reach the controller', function () {
  this.timeout(30000);
  let server: Server;
  let baseUrl: string;
  let created: Array<{ fields: Record<string, unknown>; hashedPassword?: string }>;

  beforeEach(async () => {
    created = [];
    sinon.stub(Users, 'findOne').callsFake(((q: { _id?: unknown }) => chain({
      _id: q._id, orgId: ORG, email: `${q._id}@example.invalid`, fullName: 'Admin', role: 'admin', kind: 'user', isDeleted: false, isDisabled: false,
    })) as never);
    sinon.stub(Org, 'findOne').callsFake((() => chain({ _id: ORG, accountType: 'business' })) as never);
    sinon.stub(UserActivities, 'findOne').callsFake((() => chain(null)) as never);
    sinon.stub(userAdminService, 'isUserOrgAdmin').resolves(true);

    const logger = { debug: sinon.stub(), info: sinon.stub(), warn: sinon.stub(), error: sinon.stub() } as unknown as Logger;
    const oauthSvc = new OAuthTokenService(logger, { algorithm: 'HS256', secret: JWT_SECRET }, ISSUER);
    const authMiddleware = new AuthMiddleware(logger, new AuthTokenService(JWT_SECRET, SCOPED_SECRET), () => oauthSvc);
    const controller = {
      createUser: async (req: Request, res: Response, next: NextFunction) => {
        try {
          const { userFields, hashedPassword } = await prepareStartingPassword(req.body as { email?: string; password?: string });
          const fields = { ...userFields, role: userAdminService.resolveOptionalUserRole(req.body.role) };
          created.push({ fields, hashedPassword });
          res.status(201).json({ ok: true });
        } catch (error) {
          next(error);
        }
      },
    };
    const anything: any = new Proxy(function () {}, {
      get: (_t, prop) => (prop === 'then' ? undefined : prop === Symbol.toPrimitive ? () => 60 : anything),
      apply: () => anything,
      construct: () => anything,
    });
    const container = {
      isBound: () => true,
      get: (id: string) => id === 'AuthMiddleware' ? authMiddleware
        : id === 'UserController' ? controller
        : id === 'Logger' ? logger
        : id === 'AppConfig' ? { cmBackend: 'http://127.0.0.1:1', scopedJwtSecret: SCOPED_SECRET, maxUserRequestsPerMinute: 1000 }
        : anything,
    } as unknown as Container;

    const app = express();
    app.use(express.json());
    app.use('/users', createUserRouter(container));
    app.use((err: unknown, req: Request, res: Response, next: NextFunction) => ErrorMiddleware.handleError()(err as Error, req, res, next));
    server = await new Promise<Server>((resolve) => { const s = app.listen(0, '127.0.0.1', () => resolve(s)); });
    baseUrl = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
  });

  afterEach(async () => {
    sinon.restore();
    await new Promise((resolve) => server.close(resolve));
  });

  const post = async (body: unknown) => {
    const res = await fetch(`${baseUrl}/users`, {
      method: 'POST',
      headers: { 'content-type': 'application/json', authorization: `Bearer ${session(ADMIN)}` },
      body: JSON.stringify(body),
    });
    return { status: res.status, text: await res.text() };
  };

  it('hands the controller the password, whose hash verifies, so the account can sign in', async () => {
    const r = await post({ email: DEMO, fullName: 'Alice', password: STRONG });
    expect(r.status, r.text).to.equal(201);
    expect(created).to.have.lengthOf(1);
    expect(await bcrypt.compare(STRONG, String(created[0]!.hashedPassword))).to.equal(true);
    expect(created[0]!.fields).to.include({ role: 'member' });
    expect('password' in created[0]!.fields).to.equal(false);
  });

  it('refuses a password for an address outside the demo domain with a 400', async () => {
    const r = await post({ email: 'bob@lab.test', fullName: 'Bob', password: STRONG });
    expect(r.status, r.text).to.equal(400);
    expect(r.text).to.include('only be set for demo accounts');
    expect(created).to.have.lengthOf(0);
  });

  it('refuses a weak password with a 400', async () => {
    const r = await post({ email: DEMO, fullName: 'Alice', password: 'weak' });
    expect(r.status, r.text).to.equal(400);
    expect(created).to.have.lengthOf(0);
  });

  it('keeps admin, makes an absent role member, and refuses any other value', async () => {
    expect((await post({ email: 'carol@lab.test', fullName: 'Carol', role: 'admin' })).status).to.equal(201);
    expect(created[0]!.fields).to.include({ role: 'admin' });
    for (const role of ['ADMIN', 'owner']) {
      const r = await post({ email: 'dave@lab.test', fullName: 'Dave', role });
      expect(r.status, `${role}: ${r.text}`).to.equal(400);
    }
    expect(created).to.have.lengthOf(1);
  });
});
