import { expect } from 'chai';
import express, { Router } from 'express';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import type { NextFunction, Request, Response } from 'express';
import {
  middlewareName,
  recordMountPaths,
  routeInventory,
  unionByMode,
} from '../../scripts/route-inventory/walk';
import {
  inventoryPath,
  requirePluginsBuilt,
  SWITCH_FUNCTIONS,
  SWITCHES_ON,
} from '../../scripts/route-inventory/settings';
import { servesNoRoute, servingRouter } from '../../src/libs/http/serving-router';
import { AuthMiddleware } from '../../src/libs/middlewares/auth.middleware';
import { requireScopes } from '../../src/libs/middlewares/require-scopes.middleware';
import { ValidationMiddleware } from '../../src/libs/middlewares/validation.middleware';
import { z } from 'zod';

const handler = (_req: Request, res: Response): void => {
  res.end();
};
function userAdminCheck(_req: Request, _res: Response, next: NextFunction): void {
  next();
}
function authenticate(_req: Request, _res: Response, next: NextFunction): void {
  next();
}

describe('route inventory: the Express layer walk', () => {
  before(() => {
    recordMountPaths();
  });

  it('lists every route with its full path and the middleware that runs before it', () => {
    const app = express();
    const settings = Router();
    settings.use(authenticate);
    settings.get('/value', handler);
    settings.put('/value', userAdminCheck, handler);
    const nested = Router();
    nested.delete('/:id', handler);
    settings.use('/links', nested);
    app.use('/api/v1/settings', settings);
    app.use(['/a', '/b'], Router().get('/x', handler));

    expect(routeInventory(app).routes).to.deep.equal([
      { method: 'GET', path: '/a/x', middleware: [] },
      { method: 'GET', path: '/api/v1/settings/value', middleware: ['authenticate'] },
      { method: 'PUT', path: '/api/v1/settings/value', middleware: ['authenticate', 'userAdminCheck'] },
      { method: 'DELETE', path: '/api/v1/settings/links/:id', middleware: ['authenticate'] },
      { method: 'GET', path: '/b/x', middleware: [] },
    ].sort((p, q) => `${p.path} ${p.method}`.localeCompare(`${q.path} ${q.method}`)));
  });

  it('applies a path-scoped middleware only under its path', () => {
    const app = express();
    const router = Router();
    router.use('/guarded', userAdminCheck);
    router.get('/guarded/x', handler);
    router.get('/open', handler);
    app.use('/api', router);
    const routes = routeInventory(app).routes;
    expect(routes.find((r) => r.path === '/api/guarded/x')?.middleware).to.deep.equal(['userAdminCheck']);
    expect(routes.find((r) => r.path === '/api/open')?.middleware).to.deep.equal([]);
  });

  it('follows a middleware that serves a router of its own', () => {
    const app = express();
    const inner = Router().post('/run', handler);
    const switched = servingRouter((req: Request, res: Response, next: NextFunction) => inner(req, res, next), inner);
    app.use('/api/v1/switched', switched);
    expect(routeInventory(app).routes).to.deep.equal([
      { method: 'POST', path: '/api/v1/switched/run', middleware: [] },
    ]);
    expect(routeInventory(app).handlers).to.deep.equal([]);
  });

  it('reports a function mounted at a path that is not a router', () => {
    const app = express();
    app.use('/api/v1/off', function answersNotFound(_req: Request, res: Response) {
      res.status(404).end();
    });
    expect(routeInventory(app).handlers).to.deep.equal([{ path: '/api/v1/off', name: 'answersNotFound' }]);
  });

  it('accepts a path-mounted function marked as serving no route', () => {
    const app = express();
    app.use('/api/v1/gated', servesNoRoute((_req: Request, _res: Response, next: NextFunction) => {
      next();
    }, 'passes on'));
    expect(routeInventory(app).handlers).to.deep.equal([]);
  });

  it('names the scope, validation and bound middleware the way the inventory lists them', () => {
    expect(middlewareName(requireScopes())).to.equal('requireScopes');
    expect(middlewareName(ValidationMiddleware.validate(z.object({})))).to.equal('validateRequest');
    expect(middlewareName(authenticate.bind(null))).to.equal('authenticate');
    const auth = new AuthMiddleware({} as never, {} as never, (() => null) as never);
    expect(middlewareName(auth.scopedTokenValidator('scope'))).to.equal('scopedTokenValidator');
    expect(middlewareName(auth.authenticate)).to.equal('authenticate');
    expect(middlewareName(() => undefined)).to.equal('<anonymous>');
  });

  it('lists a route served the same way in several modes once, with each mode', () => {
    const get = { method: 'GET', path: '/a', middleware: ['authenticate'] };
    const adminGet = { method: 'GET', path: '/a', middleware: ['authenticate', 'userAdminCheck'] };
    const post = { method: 'POST', path: '/b', middleware: [] };
    expect(unionByMode([
      { mode: 'one', routes: [get, post] },
      { mode: 'two', routes: [adminGet, post] },
    ])).to.deep.equal([
      { ...get, modes: ['one'] },
      { ...adminGet, modes: ['two'] },
      { ...post, modes: ['one', 'two'] },
    ]);
  });
});

describe('route inventory: what the build is set up with', () => {
  it('turns on the switch of every router configureRoutes mounts behind one', () => {
    const app = fs.readFileSync(path.join(__dirname, '../../src/app.ts'), 'utf-8');
    const body = app.slice(app.indexOf('private configureRoutes('));
    const gated = [...body.matchAll(/if \((\w+)\(\)\) \{\s*this\.app\.use\(/g)].map((m) => m[1]!);
    expect(gated).to.include('dataExplorerEnabled');
    for (const fn of gated) {
      const variable = SWITCH_FUNCTIONS[fn];
      expect(variable, `${fn} is not in SWITCH_FUNCTIONS`).to.be.a('string');
      expect(SWITCHES_ON[variable!], `${variable} is not in SWITCHES_ON`).to.equal('true');
    }
  });

  it('stops when a plug-in failed to register or to build its routes', () => {
    const failure = { plugin: 'telemetry', phase: 'start' as const, error: new Error('x') };
    expect(() => requirePluginsBuilt({ loaded: ['telemetry'], failed: [] }, [])).not.to.throw();
    expect(() => requirePluginsBuilt({ loaded: [], failed: [{ ...failure, phase: 'register' }] }, [])).to.throw(/telemetry \(register\)/);
    expect(() => requirePluginsBuilt({ loaded: ['telemetry'], failed: [] }, [failure])).to.throw(/telemetry \(start\)/);
  });

  describe('picks the inventory file the way the suite reads it', () => {
    let suite: string;
    const extension = (name: string, withInventory: boolean): string => {
      const dir = path.join(suite, name, 'suite_extensions');
      fs.mkdirSync(dir, { recursive: true });
      if (withInventory) fs.writeFileSync(path.join(dir, 'node_routes.json'), '{}');
      return path.join(dir, 'node_routes.json');
    };
    beforeEach(() => {
      suite = fs.mkdtempSync(path.join(os.tmpdir(), 'route-inventory-'));
      fs.mkdirSync(path.join(suite, 'helper'));
    });
    afterEach(() => fs.rmSync(suite, { recursive: true, force: true }));

    it('the suite\'s own with no extension', () => {
      expect(inventoryPath(suite)).to.equal(path.join(suite, 'helper', 'node_routes.json'));
    });
    it('the one extension, whether or not it holds one yet', () => {
      const own = extension('ext', false);
      expect(inventoryPath(suite)).to.equal(own);
    });
    it('the extension that holds one, when several extensions exist', () => {
      extension('a', false);
      const holding = extension('b', true);
      expect(inventoryPath(suite)).to.equal(holding);
    });
    it('refuses two inventories, or several extensions and none', () => {
      extension('a', false);
      extension('b', false);
      expect(() => inventoryPath(suite)).to.throw(/no route inventory/);
      extension('c', true);
      extension('d', true);
      expect(() => inventoryPath(suite)).to.throw(/more than one route inventory/);
    });
  });
});
