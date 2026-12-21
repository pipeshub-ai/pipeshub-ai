import { expect } from 'chai';
import express, { Router } from 'express';
import type { NextFunction, Request, Response } from 'express';
import {
  middlewareName,
  recordMountPaths,
  routeInventory,
  unionByMode,
} from '../../scripts/route-inventory/walk';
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
