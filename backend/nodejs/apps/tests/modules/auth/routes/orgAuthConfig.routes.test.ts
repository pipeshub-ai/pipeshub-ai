import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { Container } from 'inversify';
import {
  createOrgAuthConfigRouter,
  SAML_IN_MULTI_STEP_POLICY,
  signInMethodRemoved,
  signInMethodRenamed,
  signInMethodUnsupported,
} from '../../../../src/modules/auth/routes/orgAuthConfig.routes';
import * as signInRemoval from '../../../../src/modules/auth/services/signInRemoval.service';
import * as adminPassword from '../../../../src/modules/auth/utils/adminPassword';
import {
  SIGN_IN_STEP_NOT_USABLE,
  UserAccountController,
} from '../../../../src/modules/auth/controller/userAccount.controller';
import {
  GOOGLE_AUTH_CONFIG_PATH,
  MICROSOFT_AUTH_CONFIG_PATH,
} from '../../../../src/modules/auth/services/cm.service';
import { mailConfigInternalUrl } from '../../../../src/modules/user_management/constants/constants';
import { BadRequestError } from '../../../../src/libs/errors/http.errors';
import { AppConfig } from '../../../../src/modules/tokens_manager/config/config';
import { OrgAuthConfig } from '../../../../src/modules/auth/schema/orgAuthConfiguration.schema';
import { ValidationError } from '../../../../src/libs/errors/validation.error';
import type { Request, Response, NextFunction } from 'express';
import { inRequestOrg } from '../../../helpers/request-org-context';
import { useCommunitySignInLists } from '../../../helpers/sign-in-lists';
import { AuthMiddleware } from '../../../../src/libs/middlewares/auth.middleware';
import { requireSessionAuth } from '../../../../src/libs/middlewares/require-session-auth.middleware';
import { reportsLostSignInLock } from '../../../../src/modules/auth/utils/signInChanges';
import { userAdminCheck } from '../../../../src/modules/user_management/middlewares/userAdminCheck';

const mockAuthMiddleware = { authenticate: sinon.stub() };

function bindAuthMiddleware(container: Container): void {
  container
    .bind<AuthMiddleware>('AuthMiddleware')
    .toConstantValue(mockAuthMiddleware as unknown as AuthMiddleware);
}

describe('createOrgAuthConfigRouter', () => {
  let container: Container;
  let mockUserAccountController: any;
  let mockConfig: any;

  beforeEach(() => {
    container = new Container();

    mockUserAccountController = {
      getAuthMethod: sinon.stub(),
      setUpAuthConfig: sinon.stub(),
      updateAuthMethod: sinon.stub(),
    };

    mockConfig = {
      jwtSecret: 'test-secret',
      scopedJwtSecret: 'test-scoped',
    };


    container
      .bind<UserAccountController>('UserAccountController')
      .toConstantValue(mockUserAccountController);
    container
      .bind<AppConfig>('AppConfig')
      .toConstantValue(mockConfig as any);
    bindAuthMiddleware(container);
  });

  afterEach(() => {
    sinon.restore();
  });

  it('should return an Express router', () => {
    const router = createOrgAuthConfigRouter(container);
    expect(router).to.exist;
    expect(router).to.have.property('stack');
  });

  it('should register GET /authMethods route', () => {
    const router = createOrgAuthConfigRouter(container);
    const routes = router.stack
      .filter((layer: any) => layer.route)
      .map((layer: any) => ({
        path: layer.route.path,
        methods: layer.route.methods,
      }));

    const authMethodsRoute = routes.find(
      (r: any) => r.path === '/authMethods',
    );
    expect(authMethodsRoute).to.exist;
    expect(authMethodsRoute?.methods.get).to.be.true;
  });

  it('should register POST / route for setup', () => {
    const router = createOrgAuthConfigRouter(container);
    const routes = router.stack
      .filter((layer: any) => layer.route)
      .map((layer: any) => ({
        path: layer.route.path,
        methods: layer.route.methods,
      }));

    const setupRoute = routes.find((r: any) => r.path === '/');
    expect(setupRoute).to.exist;
    expect(setupRoute?.methods.post).to.be.true;
  });

  it('should register POST /updateAuthMethod route', () => {
    const router = createOrgAuthConfigRouter(container);
    const routes = router.stack
      .filter((layer: any) => layer.route)
      .map((layer: any) => ({
        path: layer.route.path,
        methods: layer.route.methods,
      }));

    const updateRoute = routes.find(
      (r: any) => r.path === '/updateAuthMethod',
    );
    expect(updateRoute).to.exist;
    expect(updateRoute?.methods.post).to.be.true;
  });

  it('should have attachContainerMiddleware as a non-route middleware', () => {
    const router = createOrgAuthConfigRouter(container);
    const middlewareLayers = router.stack.filter(
      (layer: any) => !layer.route,
    );
    expect(middlewareLayers.length).to.be.greaterThanOrEqual(1);
  });

  // A PAT or OAuth token signed with the same secret as a session must not be
  // able to change how the workspace signs in, nor may a revoked session.
  it('marks the answers of a save whose lock was lost', () => {
    const router = createOrgAuthConfigRouter(container);
    const handles = router.stack.map((layer: any) => layer.handle);
    expect(handles).to.include(reportsLostSignInLock);
    expect(handles.indexOf(reportsLostSignInLock)).to.be.below(
      router.stack.findIndex((layer: any) => layer.route),
    );
  });

  it('should require an admin with a live interactive session before every route', () => {
    const router = createOrgAuthConfigRouter(container);
    const firstRoute = router.stack.findIndex((layer: any) => layer.route);
    const guards = router.stack
      .slice(0, firstRoute)
      .map((layer: any) => layer.handle)
      // Marks answers, and guards nothing.
      .filter((handle: unknown) => handle !== reportsLostSignInLock);
    mockAuthMiddleware.authenticate.resetHistory();
    guards[1]({}, {}, () => undefined);
    expect(mockAuthMiddleware.authenticate.calledOnce).to.be.true;
    expect(guards.slice(2)).to.deep.equal([requireSessionAuth, userAdminCheck]);
  });
});

describe('POST /updateAuthMethod policy validation', () => {
  useCommunitySignInLists();

  let container: Container;
  let savedDoc: { orgId: string; authSteps: unknown; save: sinon.SinonStub };
  let findOne: sinon.SinonStub;
  /** What each settings read answers, by path; a path left out has nothing saved. */
  let settings: Record<string, unknown>;
  let getConfig: sinon.SinonStub;
  const MAIL = { host: 'smtp.example.com', port: 587, fromEmail: 'a@example.com' };

  beforeEach(() => {
    settings = { [mailConfigInternalUrl]: MAIL };
    getConfig = sinon
      .stub()
      .callsFake(async (_backend: string, path: string) => ({
        statusCode: 200,
        data: settings[path] ?? {},
      }));
    container = new Container();
    const controller = new UserAccountController(
      ...([
        { scopedJwtSecret: 'test-scoped' },
        {
          checkAdminUser: sinon.stub().resolves({ statusCode: 200, data: {} }),
        },
        {},
        {},
        { getConfig },
        {
          info: sinon.stub(),
          debug: sinon.stub(),
          warn: sinon.stub(),
          error: sinon.stub(),
        },
        {},
      ] as unknown as ConstructorParameters<typeof UserAccountController>),
    );
    container
      .bind<UserAccountController>('UserAccountController')
      .toConstantValue(controller);
    bindAuthMiddleware(container);

    savedDoc = { orgId: 'o1', authSteps: [], save: sinon.stub().resolves() };
    findOne = sinon.stub(OrgAuthConfig, 'findOne').resolves(savedDoc as never);
    sinon.stub(adminPassword, 'anAdminHasPassword').resolves(true);
  });

  afterEach(() => {
    sinon.restore();
  });

  // The router-level auth guards need a live token and session; req.user is set
  // here the way authenticate would set it.
  async function postPolicy(authMethod: unknown): Promise<{
    res: { status: sinon.SinonStub; json: sinon.SinonStub };
    error: unknown;
  }> {
    const router = createOrgAuthConfigRouter(container);
    const layer = router.stack.find(
      (l) => l.route?.path === '/updateAuthMethod',
    );
    if (!layer?.route) throw new Error('updateAuthMethod route not registered');
    const handlers = layer.route.stack.map((l) => l.handle);

    const req = {
      user: { orgId: 'o1', userId: 'u1' },
      body: { authMethod },
      query: {},
      params: {},
      headers: {},
      path: '/updateAuthMethod',
      method: 'POST',
    };
    const res = {
      status: sinon.stub().returnsThis(),
      json: sinon.stub().returnsThis(),
    };
    let error: unknown;
    for (const handle of handlers) {
      const step = { proceeded: false };
      const next: NextFunction = (err?: unknown) => {
        if (err === undefined) step.proceeded = true;
        else error = err;
      };
      await inRequestOrg(handle)(req as unknown as Request, res as unknown as Response, next);
      if (!step.proceeded) break;
    }
    return { res, error };
  }

  for (const removed of ['samlSso', 'oauth']) {
    it(`refuses a policy offering ${removed}, which 1.0 removed, and saves nothing`, async () => {
      const { res, error } = await postPolicy([
        { order: 1, allowedMethods: [{ type: removed }, { type: 'password' }] },
      ]);

      expect(error).to.be.instanceOf(ValidationError);
      expect((error as ValidationError).statusCode).to.equal(400);
      expect((error as ValidationError).message).to.equal(signInMethodRemoved(removed));
      expect(findOne.callCount).to.equal(0);
      expect(savedDoc.save.callCount).to.equal(0);
      expect(res.status.callCount).to.equal(0);
    });
  }

  it('refuses SAML in a two-step policy as removed, and under the multi-step rule', async () => {
    const { error } = await postPolicy([
      { order: 1, allowedMethods: [{ type: 'samlSso' }] },
      { order: 2, allowedMethods: [{ type: 'otp' }] },
    ]);

    const { message } = error as ValidationError;
    expect(message).to.include(signInMethodRemoved('samlSso'));
    expect(message).to.include(SAML_IN_MULTI_STEP_POLICY);
    expect(savedDoc.save.callCount).to.equal(0);
  });

  it('refuses Azure AD and names Microsoft instead', async () => {
    const { error } = await postPolicy([
      { order: 1, allowedMethods: [{ type: 'azureAd' }] },
    ]);

    expect(error).to.be.instanceOf(ValidationError);
    expect((error as ValidationError).message).to.equal(
      signInMethodRenamed('azureAd', 'microsoft'),
    );
    expect(savedDoc.save.callCount).to.equal(0);
  });

  it('accepts a two-step policy of methods that stay', async () => {
    const policy = [
      { order: 1, allowedMethods: [{ type: 'password' }] },
      { order: 2, allowedMethods: [{ type: 'otp' }] },
    ];
    const { res, error } = await postPolicy(policy);

    expect(error).to.equal(undefined);
    expect(savedDoc.save.callCount).to.equal(1);
    expect(savedDoc.authSteps).to.deep.equal(policy);
    expect(res.status.firstCall.args).to.deep.equal([200]);
  });

  const step = (order: number, ...types: string[]) => ({
    order,
    allowedMethods: types.map((type) => ({ type })),
  });

  it('refuses GitHub, which no sign-in flow implements, even beside password', async () => {
    const { error } = await postPolicy([step(1, 'password', 'github')]);

    expect(error).to.be.instanceOf(ValidationError);
    expect((error as ValidationError).message).to.equal(
      signInMethodUnsupported('github'),
    );
    expect(savedDoc.save.callCount).to.equal(0);
  });

  const notUsable: [string, unknown, Record<string, unknown>][] = [
    ['Google with no client ID', [step(1, 'google')], {}],
    ['Microsoft with no client ID', [step(1, 'microsoft')], {}],
    ['email OTP with email not set up', [step(1, 'otp')], {}],
    [
      'email OTP with email turned off',
      [step(1, 'otp')],
      { [mailConfigInternalUrl]: { ...MAIL, enabled: false } },
    ],
    [
      'a second step nobody could pass',
      [step(1, 'password'), step(2, 'otp', 'google')],
      {},
    ],
  ];
  for (const [name, policy, saved] of notUsable) {
    it(`refuses a policy that would lock everyone out: ${name}`, async () => {
      settings = saved;
      const { error } = await postPolicy(policy);

      expect(error).to.be.instanceOf(BadRequestError);
      expect((error as BadRequestError).message).to.equal(
        SIGN_IN_STEP_NOT_USABLE,
      );
      expect(savedDoc.save.callCount).to.equal(0);
    });
  }

  const usable: [string, unknown, Record<string, unknown>][] = [
    ['password beside methods not set up', [step(1, 'otp', 'google', 'password')], {}],
    ['Google with a client ID', [step(1, 'google')], { [GOOGLE_AUTH_CONFIG_PATH]: { clientId: 'g' } }],
    ['Microsoft with a client ID', [step(1, 'otp', 'microsoft')], { [MICROSOFT_AUTH_CONFIG_PATH]: { clientId: 'm' } }],
  ];
  for (const [name, policy, saved] of usable) {
    it(`accepts ${name}`, async () => {
      settings = saved;
      const { error } = await postPolicy(policy);

      expect(error).to.equal(undefined);
      expect(savedDoc.save.callCount).to.equal(1);
    });
  }

  it('saves nothing when a setting it needs cannot be read, and answers a retryable 503', async () => {
    const outage = new Error('settings unavailable');
    getConfig.rejects(outage);
    const { error } = await postPolicy([step(1, 'google')]);

    expect((error as { statusCode?: number }).statusCode).to.equal(503);
    expect((error as { cause?: unknown }).cause).to.equal(outage);
    expect(savedDoc.save.callCount).to.equal(0);
  });
});

describe('GET /signInRemoval', () => {
  afterEach(() => {
    sinon.restore();
  });

  function handler() {
    const container = new Container();
    container
      .bind<UserAccountController>('UserAccountController')
      .toConstantValue({} as UserAccountController);
    bindAuthMiddleware(container);
    const layer = createOrgAuthConfigRouter(container).stack.find(
      (l) => l.route?.path === '/signInRemoval' && (l.route as any).methods.get,
    );
    if (!layer?.route) throw new Error('signInRemoval route not registered');
    const handlers = layer.route.stack.map((l) => l.handle);
    return handlers[handlers.length - 1];
  }

  it("answers with this workspace's notice", async () => {
    const notice = { removedMethods: ['samlSso'], peopleWithoutPassword: [] };
    const find = sinon.stub(signInRemoval, 'findSignInRemovalNotice').resolves(notice);
    const res = { status: sinon.stub().returnsThis(), json: sinon.stub().returnsThis() };
    const next = sinon.stub();

    await handler()!({ user: { orgId: 'o1' } } as unknown as Request, res as unknown as Response, next);

    expect(find.calledOnceWithExactly('o1')).to.be.true;
    expect(res.status.calledWith(200)).to.be.true;
    expect(res.json.calledWith(notice)).to.be.true;
    expect(next.called).to.be.false;
  });

  it('passes a failed lookup to next', async () => {
    sinon.stub(signInRemoval, 'findSignInRemovalNotice').rejects(new Error('db down'));
    const next = sinon.stub();

    await handler()!({ user: { orgId: 'o1' } } as unknown as Request, {} as Response, next);

    expect(next.calledOnce).to.be.true;
  });
});
