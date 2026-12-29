import 'reflect-metadata';
import { expect } from 'chai';
import sinon from 'sinon';
import { Container } from 'inversify';
import { createUserRouter } from '../../../../src/modules/user_management/routes/users.routes';
import * as smtpCheck from '../../../../src/modules/user_management/middlewares/smtpConfigCheck';
import * as configUtil from '../../../../src/modules/configuration_manager/utils/util';
import { SetupRequiredError } from '../../../../src/libs/errors/setup-required.error';
import { configPaths } from '../../../../src/modules/configuration_manager/paths/paths';

type Layer = {
  route?: {
    path: string;
    methods: Record<string, boolean>;
    stack: Array<{ handle: (...args: unknown[]) => unknown }>;
  };
};

const BARE = JSON.stringify({ storageType: 'local' });

describe('Invite routes: what an invitation needs set up', () => {
  let store: { get: sinon.SinonStub };

  const containerWith = (bindStore: boolean): Container => {
    const container = new Container();
    const pass = (_req: unknown, _res: unknown, next: () => void) => next();
    container.bind('AuthMiddleware').toConstantValue({
      authenticate: sinon.stub().callsFake(pass),
      scopedTokenValidator: sinon.stub().returns(pass),
    });
    container.bind('Logger').toConstantValue({
      debug: sinon.stub(),
      info: sinon.stub(),
      error: sinon.stub(),
      warn: sinon.stub(),
    });
    container.bind('AppConfig').toConstantValue({
      cmBackend: 'http://localhost:3004',
      scopedJwtSecret: 'test-secret',
    });
    if (bindStore)
      container.bind('KeyValueStoreService').toConstantValue(store);
    return container;
  };

  const stackOf = (router: unknown): Layer[] =>
    (router as { stack: Layer[] }).stack;
  const routeOf = (router: unknown, path: string, method: string) => {
    const layer = stackOf(router).find(
      (l) => l.route?.path === path && l.route.methods[method],
    );
    expect(layer, `${method} ${path} is registered`).to.not.equal(undefined);
    return layer!.route!;
  };

  /** Runs a route's handlers in order, as the router does, until one refuses or the last has run. */
  const run = async (
    router: unknown,
    path: string,
    method: string,
    skip: number[] = [],
  ) => {
    const route = routeOf(router, path, method);
    const res = {
      status: sinon.stub().returnsThis(),
      json: sinon.stub().returnsThis(),
    };
    const req = { user: { userId: 'u1', orgId: 'o1' }, body: {}, params: {} };
    for (const [index, layer] of route.stack.entries()) {
      if (skip.includes(index)) continue;
      const next = sinon.spy();
      await layer.handle(req, res, next);
      // The gate answers after its own reads: the router does not wait for it, so neither does the handler.
      for (let wait = 0; wait < 200 && !next.called; wait++) {
        await new Promise((resolve) => setTimeout(resolve, 5));
      }
      if (next.firstCall?.args[0] !== undefined) {
        return { error: next.firstCall.args[0], res };
      }
      if (!next.called) return { error: undefined, res };
    }
    return { error: undefined, res };
  };

  beforeEach(() => {
    store = {
      get: sinon
        .stub()
        .callsFake(async (key: string) =>
          key === configPaths.storageService ? BARE : null,
        ),
    };
  });
  afterEach(() => sinon.restore());

  it('answers GET /invite-readiness ahead of GET /:id, which would take it for a user id', () => {
    const paths = stackOf(createUserRouter(containerWith(false)))
      .filter((l) => l.route?.methods.get)
      .map((l) => l.route!.path);
    expect(paths).to.include('/invite-readiness');
    expect(paths.indexOf('/invite-readiness')).to.be.lessThan(
      paths.indexOf('/:id'),
    );
  });

  it('refuses with a card for the embedding model alone while none is set up', async () => {
    sinon.stub(configUtil, 'readStoredAiModelsConfig').resolves(null);
    const { error } = await run(
      createUserRouter(containerWith(true)),
      '/invite-readiness',
      'get',
    );
    expect(error).to.be.instanceOf(SetupRequiredError);
    expect((error as SetupRequiredError).publicDetails).to.deep.equal({
      missing: ['embedding'],
    });
  });

  it('answers ready once an embedding model is set up, though storage and the chat model are not', async () => {
    sinon
      .stub(configUtil, 'readStoredAiModelsConfig')
      .resolves({ embedding: [{ provider: 'default' }] } as never);
    const { error, res } = await run(
      createUserRouter(containerWith(true)),
      '/invite-readiness',
      'get',
    );
    expect(error).to.equal(undefined);
    expect(res.json.calledOnceWithExactly({ ready: true })).to.equal(true);
  });

  it('answers ready when the install has no store to read', async () => {
    const { error, res } = await run(
      createUserRouter(containerWith(false)),
      '/invite-readiness',
      'get',
    );
    expect(error).to.equal(undefined);
    expect(res.json.calledOnce).to.equal(true);
  });

  for (const [method, path] of [
    ['post', '/bulk/invite'],
    ['post', '/bulk/invite/upload'],
    ['post', '/:id/resend-invite'],
  ] as const) {
    it(`${method.toUpperCase()} ${path} asks for email first, then for the embedding model`, () => {
      const email = () => undefined;
      sinon.stub(smtpCheck, 'smtpConfigCheck').returns(email as never);
      const handles = routeOf(
        createUserRouter(containerWith(true)),
        path,
        method,
      ).stack.map((l) => l.handle);
      const gate = handles.findIndex((h) => h.name === 'embeddingGate');
      expect(gate).to.be.greaterThan(-1);
      expect(gate).to.equal(handles.indexOf(email) + 1);
    });
  }

  it('POST /bulk/invite sends nothing while no embedding model is set up', async () => {
    sinon.stub(configUtil, 'readStoredAiModelsConfig').resolves(null);
    const email = (_req: unknown, _res: unknown, next: () => void) => next();
    sinon.stub(smtpCheck, 'smtpConfigCheck').returns(email as never);
    const router = createUserRouter(containerWith(true));
    const stack = routeOf(router, '/bulk/invite', 'post').stack;
    // Everything up to and including the gate; what follows would send the mail.
    const gate = stack.findIndex((l) => l.handle === email) + 1;
    const skipAfter = stack.map((_, i) => i).filter((i) => i > gate);
    const { error } = await run(router, '/bulk/invite', 'post', skipAfter);
    expect(error).to.be.instanceOf(SetupRequiredError);
  });

  it('keeps the other user routes free of the embedding gate', () => {
    const router = createUserRouter(containerWith(true));
    for (const [method, path] of [
      ['post', '/bulk/invite/check'],
      ['patch', '/:id/email'],
      ['get', '/:id'],
    ] as const) {
      const names = routeOf(router, path, method).stack.map(
        (l) => l.handle.name,
      );
      expect(names, `${method} ${path}`).to.not.include('embeddingGate');
    }
  });

  it('builds the router without a store, as a test or an install without one does', () => {
    expect(() => createUserRouter(containerWith(false))).to.not.throw();
  });
});
