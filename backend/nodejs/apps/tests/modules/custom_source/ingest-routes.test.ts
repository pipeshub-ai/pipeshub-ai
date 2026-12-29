/// <reference types="mocha" />
/**
 * A token holding `connector:ingest` opens no route but a marked one. The routes come from the server's own
 * wiring (Application.configureMiddleware, configureRoutes and the edition's mounts), so a router added there
 * is probed without anyone listing it, behind the real AuthMiddleware; everything else is a stub that lets a
 * request through.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import http from 'http';
import type { AddressInfo } from 'net';
import express from 'express';
import sinon from 'sinon';
import { Application } from '../../../src/app';
import { editionBoot, harnessEdition } from '../../../src/config';
import * as healthRoutes from '../../../src/modules/tokens_manager/routes/health.routes';
import { internalListenerConfig } from '../../../src/modules/agent-harness/transport/internal-listener';
import { ConfigService } from '../../../src/modules/tokens_manager/services/cm.service';
import { KeyValueStoreService } from '../../../src/libs/services/keyValueStore.service';
import { EncryptionService } from '../../../src/libs/encryptor/encryptor';
import * as cmConfig from '../../../src/modules/configuration_manager/config/config';
import { ServiceUnavailableError } from '../../../src/libs/errors/http.errors';
import { onGraphStore } from '../../helpers/graph-store';
import * as feature from '../../../src/modules/custom_source/feature';
import { isIngestMarker } from '../../../src/libs/middlewares/ingest-token';
import { INGEST_ROUTES } from '../../../src/modules/custom_source/routes';
import {
  EVERY_OTHER_SCOPE,
  pushToken,
  realAuth,
  serviceCredential,
  stubStores,
} from './ingest.helpers';

const DOOR = '/api/v1/connectors/:connectorId/ingest';

/** The push door: its routes, and the catch-alls that answer 404 for anything else beneath it. */
const PUSH_ROUTES = [
  ...INGEST_ROUTES.map(([method, sub]) => `${method.toUpperCase()} ${DOOR}${sub}`),
  `POST ${DOOR}`,
  `GET ${DOOR}/*`,
  `POST ${DOOR}/*`,
];

/** Routes marked for a push token. A push route adds itself here. */
const MARKED = [...new Set(['GET /api/v1/users/me/role', ...PUSH_ROUTES])];

/** Routes declared with a pattern only count and limit requests under the door; they answer nothing. */
const PATTERNS = ['/^\\/api\\/v1\\/connectors\\/[^/]+\\/ingest(?:\\/.*)?$/i'];

/** Routes that answer a caller with no credential at all; each must answer a push token exactly the same way. */
const PUBLIC = [
  // Browsers report blocked content, and the API description is published.
  'POST /api/v1/csp-report',
  'GET /api/v1/docs/health',
  'GET /api/v1/docs/json',
  'GET /api/v1/docs/openapi.yaml',
  'GET /api/v1/docs/*',
  'GET /api/v1/health',
  'GET /api/v1/health/services',
  'GET /api/v1/users/health',
  'GET /api/v1/userGroups/health',
  'POST /api/v1/org',
  'GET /api/v1/org/health',
  'GET /api/v1/org/exists',
  // Signing in and resetting a password.
  'POST /api/v1/userAccount/initAuth',
  'POST /api/v1/userAccount/login/otp/generate',
  'POST /api/v1/userAccount/password/forgot',
  // Each proves itself with something in the request: a webhook signature, a link or a download token.
  'POST /api/v1/agent-harness/triggers/:scheduleId/webhook',
  'POST /api/v1/connectors/user-access/link/info',
  'POST /api/v1/connectors/user-access/link/authorize',
  'POST /api/v1/connectors/user-access/link/opt-out',
  'POST /api/v1/connectors/user-access/link/complete',
  'GET /api/v1/knowledgeBase/record/:recordId/download',
  'GET /api/v1/license/grace',
  'GET /api/v1/configurationManager/public/desktopFrontendUrl',
  'GET /api/v1/health/live',
  'GET /api/v1/health/ready',
  // OAuth endpoints where the client proves itself in the body, or holds nothing yet.
  'GET /api/v1/oauth2/authorize',
  'POST /api/v1/oauth2/token',
  'POST /api/v1/oauth2/revoke',
  'POST /api/v1/oauth2/introspect',
  'POST /api/v1/oauth2/register',
  'POST /api/v1/oauth2/device_authorization',
  'POST /api/v1/agent/identity',
  'POST /api/v1/agent/identity/claim',
  'GET /api/v1/service-account-delegations/capability',
  'GET /auth.md',
  'GET /.well-known/auth.md',
  'GET /.well-known/openid-configuration',
  'GET /.well-known/oauth-authorization-server',
  'GET /.well-known/oauth-protected-resource/mcp',
  'GET /.well-known/jwks.json',
  'GET /mcp-servers/oauth/client-metadata.json',
];

const ID = 'aaaaaaaaaaaaaaaaaaaaaaaa';

const isHandlerCall = (args: unknown[]): boolean =>
  typeof (args[1] as { setHeader?: unknown } | undefined)?.setHeader ===
  'function';

// Every injected dependency is a callable that returns itself. Called as a middleware it lets the request
// through, and as a last handler it answers 299: a stub never counts as protection.
const anything: unknown = new Proxy(function stub() {}, {
  get: (_target, prop) =>
    prop === 'then'
      ? undefined
      : prop === Symbol.toPrimitive
        ? (hint: string) => (hint === 'string' ? '' : 1_000_000)
        : anything,
  apply: (_target, _self, args: unknown[]) => {
    // A controller handed only the response answers too, so that no route is left waiting.
    if (args.length === 1 && args[0] instanceof http.ServerResponse) {
      args[0].statusCode = 299;
      args[0].end();
    } else if (isHandlerCall(args)) {
      if (typeof args[2] === 'function') (args[2] as () => void)();
      else (args[1] as express.Response).status(299).end();
    }
    return anything;
  },
  construct: () => anything as object,
});

// Nothing listens on the connectors service's address: a push that passes the door is answered 503.
const CONFIG: Record<string, unknown> = {
  frontendUrl: 'http://frontend.invalid',
  connectorBackend: 'http://127.0.0.1:9',
  connectorPublicUrl: 'http://connectors.invalid',
  jwtSecret: 'walk-jwt-secret',
  scopedJwtSecret: 'walk-scoped-secret',
  trustProxy: { value: false },
};

// Rate limits are numbers: express-rate-limit would call a stub to ask for one, and hand it the response.
const appConfig = new Proxy(
  {},
  {
    get: (_target, prop) =>
      typeof prop === 'string' && /^max/.test(prop)
        ? 1_000_000
        : prop in CONFIG
          ? CONFIG[prop as string]
          : (anything as Record<string | symbol, unknown>)[prop],
  },
);

interface Layer {
  route?: {
    path: string | string[];
    methods: Record<string, boolean>;
    stack: Array<{ handle: unknown }>;
  };
}
interface RouterLike {
  stack: Layer[];
}
interface Route {
  id: string;
  method: string;
  url: string;
  handlers: unknown[];
}

const isRouter = (handler: unknown): handler is RouterLike =>
  typeof handler === 'function' &&
  handler !== anything &&
  Array.isArray((handler as Partial<RouterLike>).stack);

const concrete = (path: string): string =>
  path
    .replace(/\/+/g, '/')
    .replace(/:[A-Za-z0-9_]+(\([^)]*\))?\??/g, ID)
    .replace(/\*/g, ID);

/** The app as app.ts wires it, and every route it serves. */
function buildApp(sandbox: sinon.SinonSandbox): {
  app: express.Express;
  routes: Route[];
  prefixes: string[];
  patterns: string[];
} {
  const auth = realAuth();
  const bound: Record<string, unknown> = {
    AuthMiddleware: auth.authMiddleware,
    AuthTokenService: auth.authTokenService,
    OAuthTokenService: auth.tokenService,
    OAuthAuthMiddleware: auth.oauthAuthMiddleware,
    AppConfig: appConfig,
  };
  const container = {
    // Bound by name in some containers, by class in others.
    get: (key: unknown) =>
      bound[typeof key === 'function' ? key.name : String(key)] ?? anything,
    isBound: () => true,
    getAll: () => [],
  };

  const mounts: Array<{ parent: unknown; path: string; child: RouterLike }> = [];
  const prefixes = new Set<string>();
  const routerProto = express.Router as unknown as {
    use: (...args: unknown[]) => unknown;
  };
  const appProto = express.application as unknown as {
    use: (...args: unknown[]) => unknown;
  };
  const originalUse = routerProto.use;
  const originalAppUse = appProto.use;
  const app = express();
  routerProto.use = function (this: unknown, ...args: unknown[]) {
    const paths = [args[0]].flat().filter((p) => typeof p === 'string');
    for (const path of paths as string[]) prefixes.add(path);
    for (const handler of args.flat()) {
      if (!isRouter(handler)) continue;
      for (const path of paths.length ? (paths as string[]) : ['/']) {
        mounts.push({ parent: this, path, child: handler });
      }
    }
    return originalUse.apply(this, args);
  };

  sandbox.stub(ConfigService, 'getInstance').returns(anything as ConfigService);
  sandbox
    .stub(KeyValueStoreService, 'getInstance')
    .returns(anything as KeyValueStoreService);
  sandbox
    .stub(cmConfig, 'loadConfigurationManagerConfig')
    .returns(anything as cmConfig.ConfigurationManagerConfig);
  sandbox
    .stub(healthRoutes, 'watchServiceOutages')
    .returns(undefined as never);

  const server = new Proxy(
    Object.create(Application.prototype) as Record<string, unknown>,
    {
      get: (target, prop, receiver) =>
        typeof prop === 'string' &&
        prop.endsWith('Container') &&
        !(prop in target)
          ? container
          : Reflect.get(target, prop, receiver),
    },
  ) as Record<string, unknown> & {
    configureSecurityHeaders: (config: unknown) => void;
    configureMiddleware: (config: unknown) => void;
    configureRoutes: () => void;
    setupApiDocs: () => void;
  };
  try {
    server.app = app;
    server.drains = [];
    server.logger = anything;
    server.internalListener = internalListenerConfig({});
    server.edition = harnessEdition;
    server.configureSecurityHeaders(appConfig);
    editionBoot.mountRawRoutes(app);
    server.configureMiddleware(appConfig);
    server.configureRoutes();
    server.setupApiDocs();
  } finally {
    routerProto.use = originalUse;
    appProto.use = originalAppUse;
  }

  const routes = new Map<string, Route>();
  const patterns: string[] = [];
  const walk = (router: RouterLike, prefix: string, seen: Set<unknown>): void => {
    if (seen.has(router)) return;
    const within = new Set(seen).add(router);
    for (const layer of router.stack) {
      if (!layer.route) continue;
      for (const path of [layer.route.path].flat()) {
        if (typeof path !== 'string') {
          patterns.push(String(path));
          continue;
        }
        for (const name of Object.keys(layer.route.methods)) {
          for (const method of name === '_all' ? ['get', 'post'] : [name]) {
            const full = `${prefix}/${path}`.replace(/\/+/g, '/');
            const id = `${method.toUpperCase()} ${full.replace(/(.)\/$/, '$1')}`;
            routes.set(id, {
              id,
              method: method.toUpperCase(),
              url: concrete(full),
              handlers: layer.route.stack.map((s) => s.handle),
            });
          }
        }
      }
    }
    for (const mount of mounts.filter((m) => m.parent === router)) {
      walk(mount.child, `${prefix}/${mount.path}`, within);
    }
  };
  const root = (app as unknown as { _router: RouterLike })._router;
  for (const mount of mounts.filter((m) => m.parent === root)) {
    walk(mount.child, mount.path, new Set());
  }
  walk(root, '', new Set());

  app.use(
    (
      err: { statusCode?: number; message?: string },
      _req: express.Request,
      res: express.Response,
      next: express.NextFunction,
    ) => {
      if (res.headersSent) {
        next(err);
        return;
      }
      res.status(err.statusCode ?? 500).json({ message: err.message });
    },
  );
  return {
    app,
    routes: [...routes.values()],
    patterns,
    prefixes: [...prefixes].filter((p) => p !== '/').sort(),
  };
}

describe('a push token on every Node route', function () {
  this.timeout(180_000);

  const sandbox = sinon.createSandbox();
  onGraphStore('neo4j');
  let server: http.Server;
  let base: string;
  let routes: Route[];
  let prefixes: string[];
  let patterns: string[];
  let customSources: sinon.SinonStub;
  const env = {
    AGENT_HARNESS_WORKER_ENABLED: process.env.AGENT_HARNESS_WORKER_ENABLED,
    DATA_EXPLORER_ENABLED: process.env.DATA_EXPLORER_ENABLED,
  };

  // Building the app makes the process-wide cipher from a stubbed config; later tests must not get it.
  const cipher = EncryptionService as unknown as { instance: unknown };
  let cipherBefore: unknown;

  before(async () => {
    cipherBefore = cipher.instance;
    process.env.AGENT_HARNESS_WORKER_ENABLED = 'true';
    process.env.DATA_EXPLORER_ENABLED = 'true';
    // Before the app is built: a router that is handed the function keeps the one it was given.
    customSources = sandbox.stub(feature, 'isCustomSourcesEnabled');
    const built = buildApp(sandbox);
    routes = built.routes;
    prefixes = built.prefixes;
    patterns = built.patterns;
    server = built.app.listen(0, '127.0.0.1');
    await new Promise((resolve) => server.once('listening', resolve));
    base = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
  });

  beforeEach(() => {
    stubStores();
    customSources.resolves(true);
  });
  afterEach(() => sinon.restore());

  after(() => {
    cipher.instance = cipherBefore;
    sandbox.restore();
    server.closeAllConnections();
    server.close();
    for (const [key, value] of Object.entries(env)) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
  });

  // `from`: repeated refusals are rate limited per address, so each sweep comes from its own loopback address.
  const probe = (
    route: Route,
    token: string | null,
    headers: Record<string, string> = {},
    from = '127.0.0.1',
  ): Promise<number | 'no answer'> =>
    new Promise((resolve) => {
      const req = http.request(
        `${base}${route.url}`,
        {
          method: route.method,
          localAddress: from,
          timeout: 3000,
          headers: {
            'content-type': 'application/json',
            ...(['GET', 'HEAD'].includes(route.method)
              ? {}
              : { 'content-length': '2' }),
            ...(token ? { authorization: `Bearer ${token}` } : {}),
            ...headers,
          },
        },
        (res) => {
          resolve(res.statusCode ?? 'no answer');
          res.destroy();
        },
      );
      req.on('timeout', () => req.destroy());
      req.on('error', () => resolve('no answer'));
      req.on('close', () => resolve('no answer'));
      req.end(['GET', 'HEAD'].includes(route.method) ? undefined : '{}');
    });

  const marked = (route: Route): boolean => route.handlers.some(isIngestMarker);

  it('found the routes of the whole app', () => {
    expect(routes.length).to.be.greaterThan(850);
    for (const id of [
      'GET /api/v1/users/me/role',
      'POST /mcp',
      'GET /api/v1/oauth-clients',
      'GET /api/v1/oauth2/userinfo',
    ]) {
      expect(routes.map((r) => r.id)).to.include(id);
    }
  });

  it('a push is told so on a graph store custom sources are not offered on; no other token and no other route learns it', async () => {
    process.env.DATA_STORE = 'arangodb';
    for (const on of [true, false]) {
      customSources.resolves(on);
      const answers: Record<string, unknown> = {};
      for (const id of PUSH_ROUTES) {
        const route = routes.find((r) => r.id === id)!;
        answers[id] = [
          await probe(route, pushToken([], `ingest-store-${on}-${id}`), {}, '127.0.0.8'),
          await probe(route, null, {}, '127.0.0.9'),
        ];
      }
      expect(answers).to.deep.equal(Object.fromEntries(PUSH_ROUTES.map((id) => [id, [409, 401]])));
    }
    // The real flag is off there, so the role of a push client is not told either.
    customSources.resolves(false);
    const role = routes.find((r) => r.id === 'GET /api/v1/users/me/role')!;
    expect(await probe(role, pushToken(), { 'x-service-authorization': serviceCredential() })).to.equal(401);
  });

  it('a flag that cannot be read is told to be asked again, on the push routes and for the role', async () => {
    customSources.rejects(new ServiceUnavailableError('cannot read', { reasonCode: 'server_busy', retryAfter: '1' }));
    for (const id of PUSH_ROUTES) {
      const route = routes.find((r) => r.id === id)!;
      expect(await probe(route, pushToken([], `ingest-unread-${id}`), {}, '127.0.0.10'), id).to.equal(503);
    }
    const role = routes.find((r) => r.id === 'GET /api/v1/users/me/role')!;
    expect(await probe(role, pushToken(), { 'x-service-authorization': serviceCredential() })).to.equal(503);
  });

  it('only the reviewed routes are marked', () => {
    expect(routes.filter(marked).map((r) => r.id)).to.have.members(MARKED);
    expect(patterns.filter((p) => !PATTERNS.includes(p))).to.deep.equal([]);
  });

  // The mark alone lets every other kind of caller through: each push route must check the caller itself.
  it('lets a push token into every push route, and no other caller', async () => {
    const wrong: string[] = [];
    for (const [n, id] of PUSH_ROUTES.entries()) {
      const route = routes.find((r) => r.id === id);
      expect(route, id).to.not.equal(undefined);
      const catchAll = id.endsWith('*') || !INGEST_ROUTES.some(([m, sub]) => id === `${m.toUpperCase()} ${DOOR}${sub}`);
      const pushed = await probe(route!, pushToken([], `ingest-own-${n}`), {}, '127.0.0.5');
      if (pushed !== (catchAll ? 404 : 503)) wrong.push(`${id}: push token -> ${pushed}`);
      // Another app, holding the push scope beside others: only the door's own check stops it.
      const app = await probe(route!, pushToken(EVERY_OTHER_SCOPE, `app-${n}`), {}, '127.0.0.6');
      if (app !== 403) wrong.push(`${id}: another app -> ${app}`);
      const none = await probe(route!, null, {}, '127.0.0.7');
      if (none !== 401) wrong.push(`${id}: no token -> ${none}`);
    }
    expect(wrong).to.deep.equal([]);
  });

  for (const [name, scopes] of [
    ['its own scope', []],
    ['every other scope too', EVERY_OTHER_SCOPE],
  ] as const) {
    it(`is refused on every unmarked route, with ${name}`, async () => {
      const open: string[] = [];
      for (const [n, route] of routes.entries()) {
        if (marked(route) || PUBLIC.includes(route.id)) continue;
        // A client of its own per probe: a shared one runs into per-caller rate limits.
        const token = pushToken([...scopes], `ingest-${scopes.length}-${n}`);
        const status = await probe(route, token, {}, `127.0.0.${2 + scopes.length}`);
        if (status !== 401) open.push(`${route.id} -> ${status}`);
      }
      expect(open, 'these routes answered a push token').to.deep.equal([]);
    });
  }

  // A proxy or another catch-all is mounted with `use` and has no route to walk.
  it('gets nothing from anything else mounted beneath a prefix', async () => {
    const open: string[] = [];
    for (const [n, prefix] of prefixes.entries()) {
      for (const method of ['GET', 'POST']) {
        const id = `${method} ${prefix}/*`;
        const status = await probe(
          { id, method, url: concrete(`${prefix}/unrouted/path`), handlers: [] },
          pushToken(EVERY_OTHER_SCOPE, `ingest-p${n}`),
          {},
          '127.0.0.4',
        );
        // Delegation is not built in: one "not implemented" answer for everyone.
        const notBuilt =
          status === 501 && prefix === '/api/v1/service-account-delegations';
        // The published API description answers any path beneath it.
        const published = id === 'GET /api/v1/docs/*';
        if (status !== 401 && status !== 404 && !notBuilt && !published) open.push(`${id} -> ${status}`);
      }
    }
    expect(prefixes.length).to.be.greaterThan(60);
    expect(open).to.deep.equal([]);
  });

  it('gets nothing on a public route that a caller without a token does not', async () => {
    const different: string[] = [];
    for (const route of routes.filter((r) => PUBLIC.includes(r.id))) {
      const without = await probe(route, null);
      const with_ = await probe(route, pushToken(EVERY_OTHER_SCOPE));
      // Two requests that were never answered are not the same answer.
      if (with_ !== without || typeof without !== 'number') {
        different.push(`${route.id}: ${without} / ${with_}`);
      }
    }
    expect(different).to.deep.equal([]);
  });

  it('lists no public route that is gone', () => {
    const ids = new Set(routes.map((r) => r.id));
    expect(PUBLIC.filter((id) => !ids.has(id))).to.deep.equal([]);
  });

  describe('GET /api/v1/users/me/role', () => {
    const role = () => routes.find((r) => r.id === 'GET /api/v1/users/me/role')!;
    const withCredential = (value = serviceCredential()) => ({
      'x-service-authorization': value,
    });

    it('answers with a service credential for this lookup', async () => {
      expect(await probe(role(), pushToken(), withCredential())).to.equal(200);
    });

    it('refuses the token alone', async () => {
      expect(await probe(role(), pushToken())).to.equal(401);
    });

    it('refuses another service credential, and a forged one', async () => {
      for (const value of [
        serviceCredential(['user:lookup']),
        `Bearer ${pushToken()}`,
        'Bearer nonsense',
      ]) {
        expect(
          await probe(role(), pushToken(), withCredential(value)),
          value,
        ).to.equal(401);
      }
    });

    it('refuses while custom sources are off', async () => {
      customSources.resolves(false);
      expect(await probe(role(), pushToken(), withCredential())).to.equal(401);
    });
  });
});
