/**
 * CPS TS-1/TS-2: every route of the Node toolsets router checks the OAuth scope the
 * Python route it proxies accepts (backend/python/app/api/routes/toolsets.py, read
 * from the file so the two cannot drift); Node-only routes are classified below.
 * Each route's middleware chain runs as the router builds it, up to the controller.
 */
import 'reflect-metadata';
import { readFileSync } from 'fs';
import { resolve } from 'path';
import { expect } from 'chai';
import { createToolsetsRouter } from '../../../../src/modules/toolsets/routes/toolsets_routes';
import { OAuthScopeNames } from '../../../../src/libs/enums/oauth-scopes.enum';
import { ForbiddenError } from '../../../../src/libs/errors/http.errors';
import { requireSessionAuth } from '../../../../src/libs/middlewares/require-session-auth.middleware';

type ScopeName = keyof typeof OAuthScopeNames;
type Method = 'get' | 'post' | 'put' | 'delete' | 'patch';

const PYTHON_ROUTES = resolve(
  __dirname,
  '../../../../../../python/app/api/routes/toolsets.py',
);

/** Node routes with no Python route of the same shape (pre-instance API): scoped by what they do. */
const NODE_ONLY: Record<string, ScopeName> = {
  'post /': 'TOOLSET_WRITE',
  'get /:_/status': 'TOOLSET_READ',
  'get /:_/config': 'TOOLSET_READ',
  'post /:_/config': 'TOOLSET_WRITE',
  'put /:_/config': 'TOOLSET_WRITE',
  'delete /:_/config': 'TOOLSET_DELETE',
  'post /:_/reauthenticate': 'TOOLSET_WRITE',
  // Main's route table (#3596) reads it as a read of the toolset: it only builds the provider's URL.
  'get /:_/oauth/authorize': 'TOOLSET_READ',
};

const shape = (method: string, path: string): string =>
  `${method.toLowerCase()} ${path.replace(/\{[^}]+\}|:[A-Za-z_]+/g, ':_')}`;

function pythonScopes(): Record<string, ScopeName> {
  const source = readFileSync(PYTHON_ROUTES, 'utf-8');
  const found: Record<string, ScopeName> = {};
  const decorator =
    /@router\.(get|post|put|delete|patch)\(\s*"([^"]+)"[^\n]*?require_scopes\(([^)]*)\)/g;
  for (const [, method, path, args] of source.matchAll(decorator)) {
    // Python accepts the toolset scope Node checks, next to the older connector one.
    const scopes = [...(args as string).matchAll(/OAuthScopes\.([A-Z_]+)/g)].map((m) => m[1]);
    const scope = scopes.find((s) => s?.startsWith('TOOLSET_')) ?? scopes[0];
    if (scope) found[shape(method as string, path as string)] = scope as ScopeName;
  }
  return found;
}

interface Route {
  method: Method;
  path: string;
  stack: Array<{ handle: (req: any, res: any, next: (e?: unknown) => void) => unknown }>;
}

function routes(): Route[] {
  const container: any = {
    get: (key: string) =>
      key === 'AuthMiddleware'
        ? { authenticate: (_req: any, _res: any, next: () => void) => next() }
        : { connectorBackend: 'http://connectors.invalid' },
    isBound: () => false,
  };
  const router: any = createToolsetsRouter(container);
  return router.stack
    .filter((layer: any) => layer.route)
    .flatMap((layer: any) =>
      Object.keys(layer.route.methods).map((method) => ({
        method: method as Method,
        path: layer.route.path as string,
        stack: layer.route.stack,
      })),
    );
}

/** A route a build keeps for interactive sessions: no OAuth or PAT token reaches it, whatever its scopes. */
const sessionOnly = (route: Route): boolean =>
  route.stack.some((layer) => layer.handle === requireSessionAuth);

/** The first error the route's middlewares raise before its controller, or null when they all pass. */
async function guardError(
  route: Route,
  user: Record<string, unknown>,
  { skipSessionOnly = false } = {},
): Promise<unknown> {
  const req: any = { user, body: {}, query: {}, params: {}, headers: {}, path: route.path };
  const res: any = {};
  for (const layer of route.stack.slice(0, -1)) {
    if (skipSessionOnly && layer.handle === requireSessionAuth) continue;
    const error = await new Promise<unknown>((done) => {
      Promise.resolve(layer.handle(req, res, (e?: unknown) => done(e ?? null))).catch(done);
    });
    if (error !== null) return error;
  }
  return null;
}

const oauth = (...scopes: string[]) => ({
  userId: 'u1',
  orgId: 'o1',
  isOAuth: true,
  oauthScopes: scopes,
});

describe('toolsets router scopes (CPS TS-1, TS-2)', () => {
  const python = pythonScopes();
  const expected = (route: Route): ScopeName => {
    const key = shape(route.method, route.path);
    const scope = python[key] ?? NODE_ONLY[key];
    if (scope === undefined) {
      throw new Error(`${key}: classify this route (a Python twin or NODE_ONLY)`);
    }
    return scope;
  };

  it('TS-2 reads the Python routes it mirrors', () => {
    expect(Object.keys(python).length).to.be.greaterThan(20);
    for (const key of Object.keys(NODE_ONLY)) {
      expect(python[key], `${key} has a Python twin now`).to.equal(undefined);
    }
  });

  it('TS-1 an OAuth token without the route scope is refused before the controller', async () => {
    for (const route of routes()) {
      const error = await guardError(route, oauth('org:read'));
      expect(error, `${route.method} ${route.path}`).to.be.instanceOf(ForbiddenError);
    }
  });

  it('TS-2 the scope each route requires is its Python twin\'s, in the toolset family', async () => {
    for (const route of routes()) {
      const scope = OAuthScopeNames[expected(route)];
      // The scope check is what this asserts; a session-only route's refusal of every token is asserted below.
      const error = await guardError(route, oauth(scope), { skipSessionOnly: true });
      expect(error instanceof ForbiddenError, `${route.method} ${route.path} with ${scope}`).to.equal(false);
    }
  });

  it('TS-2 a session-only route refuses an OAuth token even with its scope', async () => {
    for (const route of routes().filter(sessionOnly)) {
      const error = await guardError(route, oauth(OAuthScopeNames[expected(route)]));
      expect(error, `${route.method} ${route.path}`).to.be.instanceOf(ForbiddenError);
    }
  });

  it('TS-1 a session token passes the scope check, as on every router', async () => {
    for (const route of routes()) {
      const error = await guardError(route, { userId: 'u1', orgId: 'o1' });
      expect(error instanceof ForbiddenError, `${route.method} ${route.path}`).to.equal(false);
    }
  });
});
