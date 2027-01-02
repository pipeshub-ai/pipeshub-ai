/// <reference types="mocha" />
/**
 * The custom source push door inside the application's own middleware chain
 * (Application.configureMiddleware), in front of a stand-in for the connectors
 * service. Only authentication is faked.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import express from 'express';
import fs from 'fs';
import http from 'http';
import type { AddressInfo } from 'net';
import path from 'path';
import { inspect } from 'node:util';
import { Container } from 'inversify';
import jwt from 'jsonwebtoken';
import sinon from 'sinon';
import yaml from 'js-yaml';
import { Application } from '../../../src/app';
import { UnauthorizedError } from '../../../src/libs/errors/http.errors';
import { loadPlugins, resetPlugins } from '../../../src/libs/plugins';
import * as rateLimit from '../../../src/libs/middlewares/rate-limit.middleware';
import { Logger } from '../../../src/libs/services/logger.service';
import {
  INGEST_LIMITS,
  INGEST_REQUEST_CODES,
} from '../../../src/modules/custom_source/limits';
import {
  createIngestDoor,
  INGEST_ROUTES,
  IngestTimings,
  pushCaller,
} from '../../../src/modules/custom_source/routes';
import { Places } from '../../../src/modules/custom_source/places';
import { ADMIN_ROUTES } from '../../../src/modules/custom_source/admin.routes';
import { onGraphStore } from '../../helpers/graph-store';
import * as feature from '../../../src/modules/custom_source/feature';
import { makeOrgContext, runWithOrgContext } from '../../../src/libs/context/orgContext';
import { captureLogRecords, LogRecord } from '../../helpers/log-capture';

const JWT_SECRET = 'door-test-jwt-secret';
const MB = 1024 * 1024;

interface Seen {
  method: string;
  url: string;
  headers: http.IncomingHttpHeaders;
  body: Buffer;
  cancelled: boolean;
}

interface Answer {
  status: number;
  headers: http.IncomingHttpHeaders;
  body: string;
  json: any;
}

/** The connectors service, as far as the door knows it. */
class StandIn {
  readonly seen: Seen[] = [];
  private readonly held: http.ServerResponse[] = [];
  answer: (res: http.ServerResponse) => void = ok;
  private server = http.createServer((req, res) => {
    const chunks: Buffer[] = [];
    req.on('data', (chunk: Buffer) => chunks.push(chunk));
    req.on('end', () => {
      const seen: Seen = {
        method: req.method!,
        url: req.url!,
        headers: req.headers,
        body: Buffer.concat(chunks),
        cancelled: false,
      };
      this.seen.push(seen);
      res.on('close', () => {
        seen.cancelled = !res.writableFinished;
      });
      this.answer(res);
    });
  });

  holdAnswers(): void {
    this.answer = (res) => this.held.push(res);
  }

  releaseAll(): void {
    this.answer = ok;
    for (const res of this.held.splice(0)) ok(res);
  }

  async start(): Promise<string> {
    return listen(this.server);
  }

  stop(): void {
    this.server.closeAllConnections();
    this.server.close();
  }
}

const ok = (res: http.ServerResponse): void => {
  res.writeHead(200, { 'content-type': 'application/json' });
  res.end('{"failed":0,"results":[]}');
};

const listen = async (server: http.Server): Promise<string> => {
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  return `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
};

const until = async (condition: () => boolean, what: string): Promise<void> => {
  const end = Date.now() + 5_000;
  while (!condition()) {
    if (Date.now() > end) throw new Error(`timed out waiting for ${what}`);
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
};

const token = (claims: Record<string, unknown> = {}): string =>
  jwt.sign(
    {
      userId: 'client-1',
      orgId: 'org-1',
      scope: 'connector:ingest',
      kind: 'app',
      client: 'ingest-1',
      ...claims,
    },
    JWT_SECRET,
  );

/** Stands for AuthMiddleware.authenticate. */
const fakeAuth = {
  authenticate(req: any, _res: unknown, next: (error?: unknown) => void) {
    try {
      const claims = jwt.verify(
        String(req.headers.authorization).slice('Bearer '.length),
        JWT_SECRET,
      ) as Record<string, any>;
      req.user = {
        userId: claims.userId,
        orgId: claims.orgId,
        isOAuth: claims.kind !== 'session',
        principalKind: claims.kind,
        oauthClientId: claims.client,
        oauthScopes: String(claims.scope).split(' '),
      };
      // As the real middleware does: the org is bound for the rest of the request.
      runWithOrgContext(
        makeOrgContext({ orgId: req.user.orgId, userId: req.user.userId, kind: 'user', source: 'jwt' }),
        next,
      );
    } catch {
      next(new UnauthorizedError('Sign in again.'));
    }
  },
};

interface Sent {
  method?: string;
  token?: string | null;
  headers?: Record<string, string>;
  body?: Buffer | string;
}

const ITEMS = '/api/v1/connectors/source-1/ingest/items';

const send = (
  origin: string,
  target: string,
  { method = 'POST', token: bearer, headers = {}, body }: Sent = {},
): Promise<Answer> =>
  new Promise((resolve, reject) => {
    // `path` as written: a URL would resolve `.` and `..` before they are sent.
    const req = http.request(origin, {
      path: target,
      method,
      agent: false,
      headers: {
        ...(bearer === null
          ? {}
          : { authorization: `Bearer ${bearer ?? token()}` }),
        ...(method === 'GET' ? {} : { 'content-type': 'application/json' }),
        ...headers,
      },
    });
    let answered = false;
    req.on('response', (res) => {
      answered = true;
      const chunks: Buffer[] = [];
      res.on('data', (chunk: Buffer) => chunks.push(chunk));
      res.on('end', () => {
        const text = Buffer.concat(chunks).toString('utf8');
        resolve({
          status: res.statusCode!,
          headers: res.headers,
          body: text,
          json: text.startsWith('{') ? JSON.parse(text) : undefined,
        });
      });
    });
    req.on('error', (error) => {
      if (!answered) reject(error);
    });
    if (method === 'GET') req.end();
    else req.end(body ?? '{"items":[]}');
  });

/** A push whose body never ends by itself. */
const sendPart = (
  origin: string,
  target = ITEMS,
  bearer = token(),
): { request: http.ClientRequest; answer: Promise<number> } => {
  const request = http.request(`${origin}${target}`, {
    method: 'POST',
    agent: false,
    headers: {
      authorization: `Bearer ${bearer}`,
      'content-type': 'application/json',
    },
  });
  const answer = new Promise<number>((resolve) => {
    request.on('response', (res) => {
      res.resume();
      resolve(res.statusCode!);
    });
    request.on('error', () => resolve(0));
  });
  request.write('{"items":[');
  return { request, answer };
};

interface Door {
  origin: string;
  app: express.Express;
  server: http.Server;
}

describe('custom source push door', function () {
  this.timeout(60_000);
  onGraphStore('neo4j');

  const standIn = new StandIn();
  let connectors: string;
  let sandbox: sinon.SinonSandbox;
  /** Records as they would be written, after the logger's own redaction. */
  let logged: LogRecord[] = [];
  const accessLines = () =>
    logged.filter((record) => record.message === 'http.request.end');
  const servers: http.Server[] = [];
  const order: string[] = [];
  /** The path each request had when the plug-ins' place in the shared guards saw it. */
  const guarded: string[] = [];

  /** The application's middleware chain, with the routes the caller adds after it. */
  const application = async (
    options: { maxRequestsPerMinute?: number; connectorBackend?: string } = {},
  ): Promise<Door> => {
    const app = new Application();
    const internals = app as any;
    internals.logger = Logger.getInstance();
    const container = new Container();
    container.bind('AuthMiddleware').toConstantValue(fakeAuth);
    internals.tokenManagerContainer = container;
    internals.configureMiddleware({
      jwtSecret: JWT_SECRET,
      scopedJwtSecret: 'door-test-scoped-secret',
      maxRequestsPerMinute: options.maxRequestsPerMinute ?? 100_000,
      connectorBackend: options.connectorBackend ?? connectors,
      connectorPublicUrl: connectors,
      trustProxy: { value: false },
    });
    const expressApp = internals.app as express.Express;
    expressApp.post('/api/v1/probe', (req, res) => {
      order.push('route');
      res.json({ parsed: req.body });
    });
    const server = http.createServer(expressApp as http.RequestListener);
    servers.push(server);
    return { origin: await listen(server), app: expressApp, server };
  };

  /** The door alone, for short timings. */
  const doorWith = async (
    timings: Partial<IngestTimings>,
    connectorUrl = connectors,
  ): Promise<string> => {
    const app = express();
    app.use(
      createIngestDoor({
        guards: [],
        caller: pushCaller(() => fakeAuth as never),
        connectorUrl: () => connectorUrl,
        timings,
      }),
    );
    const server = http.createServer(app as http.RequestListener);
    servers.push(server);
    return listen(server);
  };

  before(async () => {
    connectors = await standIn.start();
  });

  after(() => standIn.stop());

  beforeEach(async () => {
    sandbox = sinon.createSandbox();
    sinon.restore();
    logged = captureLogRecords();
    order.length = 0;
    guarded.length = 0;
    resetPlugins();
    await loadPlugins([
      {
        name: 'door-test',
        register: (context) =>
          context.useHttpMiddleware(function pluginProbe(req, _res, next) {
            guarded.push(req.path);
            order.push(`plugin parsed=${String(req.body !== undefined)}`);
            next();
          }),
      },
    ]);
    standIn.answer = ok;
    standIn.seen.length = 0;
  });

  afterEach(() => {
    standIn.releaseAll();
    for (const server of servers.splice(0)) {
      server.closeAllConnections();
      server.close();
    }
    sandbox.restore();
    sinon.restore();
    resetPlugins();
  });

  describe('the admin and credential routes of a source in the application', () => {
    const SOURCE_PATH = '/api/v1/connectors/source-1';
    const SETTINGS = `${SOURCE_PATH}/ingest-admin/settings`;
    const person = (): string => token({ kind: 'session' });

    it('counts an admin read towards the shared limit, and refuses the one over it', async () => {
      const { origin } = await application({ maxRequestsPerMinute: 2 });
      const read = () => send(origin, SETTINGS, { method: 'GET', token: person() });

      expect((await read()).status).to.equal(200);
      expect((await read()).status).to.equal(200);
      expect((await read()).status).to.equal(429);
      expect(standIn.seen.map((seen) => seen.url)).to.deep.equal([SETTINGS, SETTINGS]);
    });

    it('refuses an operator name in the query of an admin route, on a read and on a write', async () => {
      const { origin } = await application();

      for (const method of ['GET', 'PUT']) {
        const answer = await send(origin, `${SETTINGS}?a.b=1`, { method, token: person(), body: '{}' });
        expect(answer.status, method).to.equal(400);
      }
      expect(standIn.seen).to.have.length(0);
    });

    it('counts an admin route, and another connector route under the same prefix, once each', async () => {
      const { app, origin } = await application({ maxRequestsPerMinute: 10 });
      app.get(SOURCE_PATH, (_req, res) => {
        res.json({});
      });
      const left = async (target: string): Promise<string> =>
        String((await send(origin, target, { method: 'GET', token: person() })).headers['ratelimit-remaining']);

      expect(await left(SOURCE_PATH)).to.equal('9');
      expect(await left(SETTINGS)).to.equal('8');
      expect(guarded).to.deep.equal([SOURCE_PATH, SETTINGS]);
    });

    it('refuses every admin route without a sign-in or with an app token, and passes a person on as they came', async () => {
      const { origin } = await application();
      const bearer = person();

      for (const [method, sub] of ADMIN_ROUTES) {
        const path = `${SOURCE_PATH}/ingest-admin${sub.replace(':clientId', 'ingest-1')}`;
        const ask = async (held: string | null): Promise<number> =>
          (await send(origin, path, { method: method.toUpperCase(), token: held, body: '{}' })).status;
        standIn.seen.length = 0;
        expect(await ask(null), `${method} ${sub}, no sign-in`).to.equal(401);
        expect(await ask(token()), `${method} ${sub}, app token`).to.equal(403);
        expect(standIn.seen, `${method} ${sub}`).to.have.length(0);
        // Who is an admin of which source, in which organization, the connectors service decides.
        await ask(bearer);
        for (const seen of standIn.seen) {
          expect([seen.method, seen.url, seen.headers.authorization]).to.deep.equal(
            [method.toUpperCase(), path, `Bearer ${bearer}`],
          );
        }
      }
    });

    it('leaves every other path under the connectors prefix to the routers after it', async () => {
      const { app, origin } = await application();
      const others = [
        `${SOURCE_PATH}/ingest-admin`,
        `${SOURCE_PATH}/ingest-admin/unknown`,
        `${SOURCE_PATH}/toggle`,
        '/api/v1/connectors/record/lookup',
      ];
      app.all(others, (req, res) => {
        res.json({ path: req.path, parsed: req.body !== undefined });
      });

      for (const path of others) {
        const answer = await send(origin, path, { token: person(), body: '{}' });
        expect(answer.json, path).to.deep.equal({ path, parsed: true });
      }
      expect(standIn.seen).to.have.length(0);
    });

    it('shows the shared guards the whole path of every route of the three custom source routers', async () => {
      const { app, origin } = await application();
      // Mounted as configureRoutes mounts it.
      app.use('/api/v1/connectors', (new Application() as any).createCustomSourceCredentials.call({
        tokenManagerContainer: { get: () => fakeAuth },
      }));
      const layers = (router: any): Array<[string, string]> =>
        router.stack.flatMap((layer: any) =>
          layer.route
            ? Object.keys(layer.route.methods).map((method) => [method, layer.route.path])
            : [],
        );
      const concrete = (route: string): string =>
        route.replace(':connectorId', 'source-1').replace(':clientId', 'ingest-1');
      // The one internal route is refused to outside callers ahead of the shared guards.
      const credentialRoutes = layers((app as any)._router.stack.at(-1).handle)
        .filter(([, route]) => !route.startsWith('/internal/'));
      const routes: Array<[string, string]> = [
        ...INGEST_ROUTES.map(([method, sub]): [string, string] => [method, `${SOURCE_PATH}/ingest${sub}`]),
        ...ADMIN_ROUTES.map(([method, sub]): [string, string] => [method, concrete(`${SOURCE_PATH}/ingest-admin${sub}`)]),
        ...credentialRoutes.map(([method, route]): [string, string] => [method, concrete(`/api/v1/connectors${route}`)]),
      ];
      expect(credentialRoutes.length, 'the credential routes were read').to.be.at.least(3);

      // With no token: the guards run first, and nothing reaches the connectors service.
      for (const [method, path] of routes) {
        guarded.length = 0;
        await send(origin, path, { method: method.toUpperCase(), token: null, body: '{}' });
        expect(guarded, `${method} ${path}`).to.deep.equal([path]);
      }
    });
  });

  describe('in the application', () => {
    it('runs the limiter, plug-ins and query-name guard of other routes in the order they had', async () => {
      const limiter: express.RequestHandler = function globalLimiter(
        req,
        _res,
        next,
      ) {
        order.push(`limiter parsed=${String(req.body !== undefined)}`);
        next();
      };
      const made = sandbox
        .stub(rateLimit, 'createGlobalRateLimiter')
        .returns(limiter);
      const { app, origin } = await application();

      const names: string[] = (app as any)._router.stack.map(
        (layer: { name: string }) => layer.name,
      );
      const from = names.indexOf('jsonParser');
      expect(names.slice(from)).to.deep.equal([
        'jsonParser', // /mcp
        'answerBodyTooLarge',
        '<anonymous>', // the webhook triggers' raw body
        'jsonParser', // person text
        'jsonParser',
        'urlencodedParser',
        'noStoreForRefusedBody', // for errors alone, at the dashboards' addresses
        'xssSanitizationMiddleware',
        '<anonymous>', // internal route guard
        'globalLimiter',
        'pluginProbe',
        'operatorKeyGuardMiddleware',
        'reloadOtherApiProcesses',
        'bound dispatch', // the probe this test added
      ]);
      expect(
        names.slice(from - 2, from),
        'the two doors, ahead of the body parsers',
      ).to.deep.equal(['router', 'router']);
      const paths = (app as any)._router.stack.map(
        (layer: { route?: { path: string } }) => layer.route?.path,
      );
      expect(paths.slice(from - 4, from - 2), 'health ahead of them').to.deep.equal([
        '/api/v1/health/live',
        '/api/v1/health/ready',
      ]);

      await send(origin, '/api/v1/probe', { body: '{"a":1}' });
      expect(order).to.deep.equal([
        'limiter parsed=true',
        'plugin parsed=true',
        'route',
      ]);
      expect(made.callCount, 'one limiter for both').to.equal(1);

      order.length = 0;
      await send(origin, ITEMS);
      expect(order).to.deep.equal([
        'limiter parsed=false',
        'plugin parsed=false',
      ]);
    });

    it('refuses, and does not leave the call unanswered, when no org is bound', async () => {
      sandbox
        .stub(fakeAuth, 'authenticate')
        .callsFake((req: any, _res, next) => {
          req.user = {
            userId: 'u',
            orgId: 'org-1',
            isOAuth: true,
            principalKind: 'app',
            oauthClientId: 'ingest-1',
            oauthScopes: ['connector:ingest'],
          };
          next();
        });
      const { origin } = await application();

      const answer = await send(origin, ITEMS, { body: '{"items":[]}' });

      expect(answer.status).to.equal(500);
      expect(standIn.seen).to.have.length(0);
    });

    it('answers its paths itself: the shared parsers never read them', async () => {
      const { origin } = await application();
      const unknown = await send(
        origin,
        '/api/v1/connectors/s/ingest/nothing',
        {
          body: 'not json',
        },
      );
      expect(unknown.status).to.equal(404);
      expect(unknown.json.error.reasonCode).to.equal('not_found');
      // What is not a route of a full sync; the routes themselves are passed on and answered there.
      for (const sub of ['', '/s_1/complete', '/s_1/other']) {
        const fullSync = await send(
          origin,
          `/api/v1/connectors/s/ingest/sessions${sub}`,
          { method: 'GET' },
        );
        expect(fullSync.status).to.equal(404);
        expect(fullSync.json.error.reasonCode).to.equal('not_offered');
      }
      const wrongMethod = await send(origin, ITEMS, { method: 'PUT' });
      expect(wrongMethod.status, wrongMethod.body).to.equal(404);
      const badId = await send(origin, '/api/v1/connectors/a%2Fb/ingest/items');
      expect(badId.status, badId.body).to.equal(404);
      expect(standIn.seen).to.have.length(0);

      const items = await send(origin, ITEMS, { body: 'not json' });
      expect(items.status, 'Python judges the text').to.equal(200);
      expect(standIn.seen[0]!.body.toString()).to.equal('not json');
    });

    it('passes on no session id that would name another route', async () => {
      const { origin } = await application();
      for (const id of ['%2E%2E', '%2E', 'a%2F..']) {
        const out = await send(
          origin,
          `/api/v1/connectors/source-1/ingest/sessions/${id}/abort`,
          { body: '{}' },
        );
        expect(out.status, id).to.equal(404);
      }
      expect(standIn.seen).to.have.length(0);
    });

    it('logs the access line under the route, without the query', async () => {
      const { origin } = await application();
      await send(origin, `${ITEMS}?cursor=SECRETCURSOR`);
      await until(() => accessLines().length > 0, 'the access line');
      expect(accessLines()[0]).to.include({
        route: '/api/v1/connectors/:connectorId/ingest/items',
      });
      expect(inspect(logged, { depth: null })).to.not.include('SECRETCURSOR');
    });

    it('answers 429 after 1000 bad tokens, for reads and writes', async () => {
      const { origin } = await application({ maxRequestsPerMinute: 1000 });
      const bad = (method: string) =>
        send(origin, method === 'GET' ? ITEMS.slice(0, -6) : ITEMS, {
          method,
          token: 'bad',
        });
      const statuses: number[] = [];
      for (let sent = 0; sent < 1000; sent += 50) {
        const batch = await Promise.all(
          Array.from({ length: 50 }, (_, index) =>
            bad(index % 2 ? 'GET' : 'POST'),
          ),
        );
        statuses.push(...batch.map((answer) => answer.status));
      }
      expect(new Set(statuses)).to.deep.equal(new Set([401]));
      for (const method of ['GET', 'POST']) {
        const refused = await bad(method);
        expect(refused.status, method).to.equal(429);
        expect(refused.headers['cache-control']).to.equal('no-store');
        expect(refused.headers['retry-after']).to.match(/^\d+$/);
      }
      expect(standIn.seen).to.have.length(0);
    });

    it('counts requests to paths it does not have, and ones with a malformed escape', async () => {
      for (const target of [
        '/api/v1/connectors/s/ingest/nothing',
        '/api/v1/connectors/%zz/ingest/items',
        '/api/v1/connectors/%zz/ingest',
        '/api/v1/connectors/x/ingest/%zz',
      ]) {
        const { origin } = await application({ maxRequestsPerMinute: 2 });
        const statuses: number[] = [];
        for (let sent = 0; sent < 3; sent += 1) {
          statuses.push((await send(origin, target, { token: 'bad' })).status);
        }
        expect(statuses[2], `${target}: ${statuses.join()}`).to.equal(429);
      }
      expect(standIn.seen).to.have.length(0);
    });

    it('counts the rate limit for each credential, not for the address', async () => {
      const { origin } = await application({ maxRequestsPerMinute: 2 });
      const as = async (userId: string) =>
        (await send(origin, ITEMS, { token: token({ userId }) })).status;
      expect([await as('a'), await as('a'), await as('a')]).to.deep.equal([
        200, 200, 429,
      ]);
      expect(await as('b')).to.equal(200);
    });

    it('refuses query parameter names that act as operators', async () => {
      const { origin } = await application();
      const answer = await send(origin, `${ITEMS}/../problems?a.b=1`, {
        method: 'GET',
      });
      expect(answer.status).to.equal(400);
      expect(answer.json.error.reasonCode).to.equal('invalid_request');
      expect(standIn.seen).to.have.length(0);
    });
  });

  describe('the caller', () => {
    let origin: string;
    beforeEach(async () => {
      ({ origin } = await application());
    });

    it('asks a caller with no good token to sign in', async () => {
      for (const bearer of [null, 'bad']) {
        const answer = await send(origin, ITEMS, { token: bearer });
        expect(answer.status).to.equal(401);
        expect(answer.json.error.reasonCode).to.equal('not_authenticated');
        expect(answer.headers['www-authenticate']).to.equal('Bearer');
      }
      expect(standIn.seen).to.have.length(0);
    });

    it('refuses a person, a personal token and an app without the push scope', async () => {
      for (const claims of [
        { kind: 'session' },
        { kind: 'user' },
        { scope: 'connector:write connector:sync' },
      ]) {
        const answer = await send(origin, ITEMS, { token: token(claims) });
        expect(answer.status, JSON.stringify(claims)).to.equal(403);
        expect(answer.json.error.reasonCode).to.equal('wrong_credential');
      }
      expect(standIn.seen).to.have.length(0);
    });

    it('refuses every other kind of caller on every push route', async () => {
      const callers: Array<[string, Record<string, unknown>]> = [
        ['a person signed in', { kind: 'session' }],
        ['a personal token', { kind: 'user', client: 'pat-org-1' }],
        ['a person through a push client', { kind: 'user' }],
        ['a service account', { kind: 'service' }],
        ['an ordinary app holding the scope', { client: 'cli-1' }],
        ['a client with no id', { client: undefined }],
        ['another scope', { scope: 'connector:write' }],
        ['the scope and more', { scope: 'connector:ingest connector:write' }],
      ];
      for (const [method, sub] of INGEST_ROUTES) {
        for (const [name, claims] of callers) {
          const answer = await send(origin, `${ITEMS.slice(0, -6)}${sub}`, {
            method: method.toUpperCase(),
            token: token(claims),
          });
          expect(answer.status, `${method} ${sub}: ${name}`).to.equal(403);
          expect(answer.json.error.reasonCode).to.equal('wrong_credential');
        }
      }
      expect(standIn.seen).to.have.length(0);
    });
  });

  describe('a route the API description gives no body', () => {
    let origin: string;
    beforeEach(async () => {
      ({ origin } = await application());
    });

    const bare = (
      method: string,
      target: string,
      headers: Record<string, string> = {},
    ): Promise<number> =>
      new Promise((resolve, reject) => {
        const req = http.request(`${origin}${target}`, {
          method,
          agent: false,
          headers: { authorization: `Bearer ${token()}`, ...headers },
        });
        req.on('response', (res) => {
          res.resume();
          resolve(res.statusCode!);
        });
        req.on('error', reject);
        req.end();
      });

    const ABORT = '/api/v1/connectors/source-1/ingest/sessions/s-1/abort';

    it('takes every such push operation with no body', async () => {
      const spec = yaml.load(
        fs.readFileSync(
          path.join(__dirname, '../../../src/modules/api-docs/pipeshub-openapi.yaml'),
          'utf8',
        ),
      ) as { paths: Record<string, Record<string, { requestBody?: unknown }>> };
      const operations = Object.entries(spec.paths)
        .filter(([route]) => /\/ingest(\/|$)/.test(route))
        .flatMap(([route, methods]) =>
          Object.entries(methods)
            .filter(
              ([method, operation]) =>
                ['post', 'put', 'patch', 'delete'].includes(method) &&
                operation.requestBody === undefined,
            )
            .map(([method]) => [method.toUpperCase(), route] as const),
        );
      expect(operations).to.not.be.empty;
      for (const [method, route] of operations) {
        const target = `/api/v1${route.replace('{connectorId}', 'source-1').replace(/\{[^}]+\}/g, 'x-1')}`;
        expect(await bare(method, target), `${method} ${route}`).to.equal(200);
      }
      expect(standIn.seen).to.have.length(operations.length);
    });

    it('still takes an empty object there, and nothing that is not JSON', async () => {
      expect((await send(origin, ABORT, { body: '{}' })).status).to.equal(200);
      const text = await send(origin, ABORT, {
        headers: { 'content-type': 'text/plain' },
        body: 'stop',
      });
      expect(text.status).to.equal(415);
      expect(
        await bare('POST', ABORT, { 'transfer-encoding': 'chunked' }),
      ).to.equal(415);
    });

    it('lets no other push route go without its body', async () => {
      expect(await bare('POST', ITEMS)).to.equal(415);
      expect(
        await bare('POST', '/api/v1/connectors/source-1/ingest/sessions/s-1/complete'),
      ).to.equal(415);
      expect(standIn.seen).to.be.empty;
    });
  });

  describe('the relay', () => {
    let origin: string;
    beforeEach(async () => {
      ({ origin } = await application());
    });

    it('sends the text and the named headers unchanged, and nothing else', async () => {
      const bearer = token();
      const text =
        '{ "items": [ {"version": 12345678901234567890, "title": "<b>é</b>"} ] }\n';
      await send(origin, `${ITEMS}?limit=1&cursor=a%20b`, {
        token: bearer,
        body: text,
        headers: {
          'content-type': 'application/json; charset=utf-8',
          'if-match': '"v3"',
          'x-request-id': 'trace-42',
          cookie: 'session=1',
          'x-service-authorization': 'Bearer forged',
        },
      });
      const [seen] = standIn.seen;
      expect(seen!.body.toString('utf8')).to.equal(text);
      expect(seen!.method).to.equal('POST');
      expect(seen!.url).to.equal(
        '/api/v1/connectors/source-1/ingest/items?limit=1&cursor=a%20b',
      );
      expect(seen!.headers).to.include({
        authorization: `Bearer ${bearer}`,
        'content-type': 'application/json; charset=utf-8',
        'if-match': '"v3"',
        'x-request-id': 'trace-42',
      });
      expect(seen!.headers).to.not.have.any.keys(
        'cookie',
        'x-service-authorization',
      );
    });

    it('sends these headers and no other', async () => {
      await send(origin, ITEMS, {
        headers: {
          'if-match': '"v3"',
          cookie: 'session=1',
          'x-forwarded-for': '10.0.0.1',
          'x-org-id': 'org-2',
          'x-user-id': 'admin',
          'x-anything': '1',
        },
      });
      // `fetch` adds its own to the four passed on and the request's ids.
      expect(Object.keys(standIn.seen[0]!.headers).sort()).to.deep.equal([
        'accept',
        'accept-encoding',
        'accept-language',
        'authorization',
        'cache-control',
        'connection',
        'content-length',
        'content-type',
        'host',
        'if-match',
        'pragma',
        'sec-fetch-mode',
        'user-agent',
        'x-pipeshub-origin-channel',
        'x-request-id',
      ]);
    });

    it('passes no Location with a refusal', async () => {
      standIn.answer = (res) => {
        res.writeHead(307, { location: `${connectors}/elsewhere` });
        res.end();
      };
      const answer = await send(origin, ITEMS);
      expect(answer.status).to.equal(502);
      expect(answer.headers).to.not.have.property('location');
    });

    it('says when to try again after a 503 that does not', async () => {
      standIn.answer = (res) => {
        res.writeHead(503);
        res.end();
      };
      const answer = await send(origin, ITEMS);
      expect(answer.status).to.equal(503);
      expect(answer.json.error.reasonCode).to.equal('server_busy');
      expect(answer.headers['retry-after']).to.match(/^\d+$/);
    });

    it('passes every route to the same path', async () => {
      for (const [method, sub] of INGEST_ROUTES) {
        const answer = await send(
          origin,
          `/api/v1/connectors/source-1/ingest${sub}`,
          { method: method.toUpperCase() },
        );
        expect(answer.status, `${method} ${sub}`).to.equal(200);
      }
      expect(
        standIn.seen.map((seen) => [seen.method.toLowerCase(), seen.url]),
      ).to.deep.equal(
        INGEST_ROUTES.map(([method, sub]) => [
          method,
          `/api/v1/connectors/source-1/ingest${sub}`,
        ]),
      );
    });

    it('answers with the status, Location, Retry-After and ETag of the service', async () => {
      standIn.answer = (res) => {
        res.writeHead(202, {
          'content-type': 'application/json',
          location: '/api/v1/connectors/source-1/ingest/x',
          'retry-after': '7',
          etag: '"v4"',
        });
        res.end('{"state":"applying"}');
      };
      const answer = await send(origin, ITEMS, {
        headers: { 'x-request-id': 'trace-43', 'if-none-match': '"v4"' },
      });
      expect(answer.status).to.equal(202);
      expect(answer.body).to.equal('{"state":"applying"}');
      expect(answer.headers).to.include({
        location: '/api/v1/connectors/source-1/ingest/x',
        'retry-after': '7',
        etag: '"v4"',
        'cache-control': 'no-store',
        'x-request-id': 'trace-43',
      });
    });

    it('adds no ETag of its own', async () => {
      const answer = await send(origin, ITEMS.slice(0, -6), { method: 'GET' });
      expect(answer.headers).to.not.have.property('etag');
    });

    it('answers the details and field errors of a refusal once, not nested', async () => {
      const refuse = (more: object) => {
        standIn.answer = (res) => {
          res.writeHead(400, { 'content-type': 'application/json' });
          res.end(
            JSON.stringify({
              detail: {
                reasonCode: 'invalid_request',
                message: 'No.',
                ...more,
              },
            }),
          );
        };
      };
      const fieldErrors = [{ field: 'items', message: 'too many' }];
      refuse({ details: { limit: 'itemsPerRequest', max: 100 }, fieldErrors });
      const both = await send(origin, ITEMS);
      expect(both.json.error.details).to.deep.equal({
        limit: 'itemsPerRequest',
        max: 100,
      });
      expect(both.json.error.fieldErrors).to.deep.equal(fieldErrors);
      refuse({ fieldErrors });
      const one = await send(origin, ITEMS);
      expect(one.json.error).to.not.have.property('details');
      expect(one.json.error.fieldErrors).to.deep.equal(fieldErrors);
    });

    const fromPython = Object.entries(INGEST_REQUEST_CODES).filter(
      // Node reads the body, so this one is never the service's.
      ([code]) => code !== 'body_timeout',
    );
    for (const [reasonCode, { status }] of fromPython) {
      it(`keeps ${status} ${reasonCode} of the service`, async () => {
        standIn.answer = (res) => {
          res.writeHead(status, {
            'content-type': 'application/json',
            ...(status === 429 || status === 503 ? { 'retry-after': '3' } : {}),
          });
          res.end(
            JSON.stringify({
              detail: { reasonCode, message: 'As said.', sessionId: 's_1' },
            }),
          );
        };
        const answer = await send(origin, ITEMS);
        expect(answer.status).to.equal(status);
        expect(answer.json.error.reasonCode).to.equal(reasonCode);
        if (status < 500 && status !== 429) {
          expect(answer.json.error.details).to.deep.equal({ sessionId: 's_1' });
        }
        if (status === 429 || status === 503) {
          expect(answer.headers['retry-after']).to.equal('3');
        }
        if (status === 401) {
          expect(answer.headers['www-authenticate']).to.equal('Bearer');
        }
        expect(standIn.seen, 'tried once').to.have.length(1);
      });
    }

    it('answers 502 for a failure of the service, without its words', async () => {
      standIn.answer = (res) => {
        res.writeHead(500, { 'content-type': 'application/json' });
        res.end('{"detail":"INTERNALS"}');
      };
      const answer = await send(origin, ITEMS);
      expect(answer.status).to.equal(502);
      expect(answer.body).to.not.include('INTERNALS');
      expect(standIn.seen).to.have.length(1);
    });

    it('does not follow a redirect', async () => {
      standIn.answer = (res) => {
        res.writeHead(307, { location: `${connectors}/elsewhere` });
        res.end();
      };
      expect((await send(origin, ITEMS)).status).to.equal(502);
      expect(standIn.seen).to.have.length(1);
    });

    it('answers 503 when the service cannot be reached', async () => {
      const closed = http.createServer();
      const url = await listen(closed);
      await new Promise((resolve) => closed.close(resolve));
      const door = await application({ connectorBackend: url });
      const answer = await send(door.origin, ITEMS);
      expect(answer.status).to.equal(503);
      expect(answer.json.error.reasonCode).to.equal('server_busy');
      expect(answer.headers['retry-after']).to.match(/^\d+$/);
    });

    it('cancels the call to the service when the client hangs up, and frees the place', async () => {
      standIn.holdAnswers();
      const clients = Array.from({ length: 4 }, () => {
        const sent = sendPart(origin);
        sent.request.end(']}');
        return sent.request;
      });
      await until(() => standIn.seen.length === 4, 'four calls');
      for (const client of clients) client.destroy();
      await until(
        () => standIn.seen.every((seen) => seen.cancelled),
        'the calls to be cancelled',
      );
      standIn.releaseAll();
      expect((await send(origin, ITEMS)).status).to.equal(200);
    });

    it('logs nothing of a body or a token, whatever fails', async () => {
      const bearer = token({ userId: 'client-log' });
      const body = '{"items":[{"title":"BODYMARKER"}]}';
      const refusals: Array<[number, string]> = [
        [
          409,
          '{"detail":{"reasonCode":"source_paused","message":"BODYMARKER"}}',
        ],
        [400, '{"detail":"BODYMARKER"}'],
        [500, '{"detail":"BODYMARKER"}'],
      ];
      for (const [status, content] of refusals) {
        standIn.answer = (res) => {
          res.writeHead(status, { 'content-type': 'application/json' });
          res.end(content);
        };
        await send(origin, ITEMS, { token: bearer, body });
      }
      await send(origin, ITEMS, { token: `${bearer}x`, body });
      await send(origin, ITEMS, {
        token: bearer,
        body,
        headers: { 'content-encoding': 'gzip' },
      });
      await until(() => accessLines().length === 5, 'five access lines');
      const all = inspect(logged, { depth: null, maxStringLength: null });
      expect(all).to.include('http.request.error');
      expect(all).to.not.include('BODYMARKER');
      expect(all).to.not.include(bearer.split('.')[2]);
    });
  });

  describe('the body', () => {
    let origin: string;
    beforeEach(async () => {
      ({ origin } = await application());
    });

    const limits: Array<[string, number]> = [
      ['/items', 8 * MB],
      ['/delete', MB],
      ['/items/access', MB],
      ['/access/changes', MB],
      ['/status', MB],
      ['/uploads/complete', MB],
      ['/uploads/abort', MB],
      ['/schema', MB],
    ];
    for (const [sub, limit] of limits) {
      it(`of ${sub} is at most ${limit} bytes`, async () => {
        const target = `/api/v1/connectors/source-1/ingest${sub}`;
        const method = sub === '/schema' ? 'PUT' : 'POST';
        const full = await send(origin, target, {
          method,
          body: Buffer.alloc(limit, 'a'),
        });
        expect(full.status).to.equal(200);
        expect(standIn.seen[0]!.body.length).to.equal(limit);
        for (const headers of [{}, { 'transfer-encoding': 'chunked' }]) {
          const over = await send(origin, target, {
            method,
            body: Buffer.alloc(limit + 1, 'a'),
            headers: headers as Record<string, string>,
          });
          expect(over.status).to.equal(413);
          expect(over.json.error).to.deep.include({
            reasonCode: 'body_too_large',
            details: {
              limit:
                limit === INGEST_LIMITS.requestBytes
                  ? 'requestBytes'
                  : 'urgentRequestBytes',
              max: limit,
            },
          });
        }
        expect(standIn.seen).to.have.length(1);
      });
    }

    it('is JSON and not compressed, else 415', async () => {
      const refused: Array<Record<string, string>> = [
        { 'content-encoding': 'gzip' },
        { 'content-type': 'text/plain' },
        { 'content-type': 'application/json; charset=utf-16' },
      ];
      for (const headers of refused) {
        const answer = await send(origin, ITEMS, { headers });
        expect(answer.status, JSON.stringify(headers)).to.equal(415);
        expect(answer.json.error.reasonCode).to.equal('unsupported_media_type');
      }
      expect(standIn.seen).to.have.length(0);
    });
  });

  describe('places', () => {
    it('answers 408 to a slow sender, and cuts it off if it goes on', async () => {
      const origin = await doorWith({
        bodyMs: 100,
        urgentBodyMs: 20,
        unreadBodyGraceMs: 50,
      });
      const slow = sendPart(origin);
      const closed = new Promise((resolve) =>
        slow.request.on('socket', (socket) => socket.on('close', resolve)),
      );
      expect(await slow.answer).to.equal(408);
      await closed;
      const urgent = sendPart(
        origin,
        '/api/v1/connectors/source-1/ingest/delete',
      );
      expect(await urgent.answer).to.equal(408);
      urgent.request.destroy();
      expect(standIn.seen).to.have.length(0);
    });

    it('keeps no working place for a sender whose body is not there yet', async () => {
      const origin = await doorWith({ placeWaitMs: 100 });
      const slow = [sendPart(origin), sendPart(origin), sendPart(origin)];
      standIn.holdAnswers();
      const full = Array.from({ length: 4 }, () => send(origin, ITEMS));
      await until(
        () => standIn.seen.length === 4,
        'all four places of the source to be free for whole bodies',
      );
      standIn.releaseAll();
      await Promise.all(full);
      for (const sent of slow) sent.request.destroy();
    });

    it('holds four bodies of an org at a time, keeps one more for a removal, and lets others pass', async () => {
      const origin = await doorWith({ placeWaitMs: 100 });
      const slow = Array.from({ length: 4 }, () => sendPart(origin));
      await new Promise((resolve) => setTimeout(resolve, 100));
      const fifth = await send(origin, ITEMS);
      expect(fifth.status).to.equal(503);
      expect(fifth.json.error.reasonCode).to.equal('server_busy');
      expect(fifth.headers['retry-after']).to.equal('1');
      const removal = await send(
        origin,
        '/api/v1/connectors/source-1/ingest/delete',
      );
      expect(removal.status).to.equal(200);
      const other = await send(origin, ITEMS, {
        token: token({ orgId: 'org-2' }),
      });
      expect(other.status).to.equal(200);

      // Given back when a sender hangs up.
      slow[0]!.request.destroy();
      await new Promise((resolve) => setTimeout(resolve, 50));
      expect((await send(origin, ITEMS)).status).to.equal(200);
      for (const sent of slow) sent.request.destroy();
    });

    it('counts a credential, so that made-up source ids do not shut out another source of the org', async () => {
      const origin = await doorWith({ placeWaitMs: 1_500, urgentBodyMs: 400 });
      const taken = sinon.spy(Places.prototype, 'take');
      const invented = Array.from({ length: 40 }, (_, i) =>
        sendPart(origin, `/api/v1/connectors/made-up-${i}/ingest/delete`),
      );
      await new Promise((resolve) => setTimeout(resolve, 100));
      const removal = await send(
        origin,
        '/api/v1/connectors/source-2/ingest/delete',
        { token: token({ client: 'ingest-2' }) },
      );
      expect(removal.status).to.equal(200);
      // What is remembered is keyed by credentials, which exist; never by what a path says.
      expect([...new Set(taken.args.map((args) => args[1]))]).to.have.members([
        'ingest-1',
        'ingest-2',
      ]);
      for (const sent of invented) sent.request.destroy();
    });

    it('refuses a push caller that has no client id', async () => {
      sandbox
        .stub(fakeAuth, 'authenticate')
        .callsFake((req: any, _res, next) => {
          req.user = {
            userId: 'u',
            orgId: 'org-1',
            isOAuth: true,
            principalKind: 'app',
            oauthScopes: ['connector:ingest'],
          };
          next();
        });
      const origin = await doorWith({});

      const answer = await send(origin, ITEMS);

      expect(answer.status).to.equal(403);
      expect(standIn.seen).to.have.length(0);
    });

    it('works on four requests of a source, still takes a removal, and answers 503 to the next', async () => {
      const origin = await doorWith({ placeWaitMs: 100 });
      standIn.holdAnswers();
      const running = Array.from({ length: 4 }, () => send(origin, ITEMS));
      await until(() => standIn.seen.length === 4, 'four calls');
      const fifth = await send(origin, ITEMS);
      expect(fifth.status).to.equal(503);
      expect(fifth.headers['retry-after']).to.equal('1');
      const removal = send(origin, '/api/v1/connectors/source-1/ingest/delete');
      await until(() => standIn.seen.length === 5, 'the removal');
      // Another org naming the same source takes none of its places.
      const other = send(origin, ITEMS, { token: token({ orgId: 'org-2' }) });
      await until(() => standIn.seen.length === 6, "the other org's call");
      // State reads need no working place.
      const read = send(origin, ITEMS.slice(0, -6), { method: 'GET' });
      await until(() => standIn.seen.length === 7, 'the read');
      standIn.releaseAll();
      await Promise.all([...running, removal, other, read]);
    });

    const sleep = (ms: number) =>
      new Promise((resolve) => setTimeout(resolve, ms));
    const at = (sub: string) => `/api/v1/connectors/source-1/ingest${sub}`;

    it('keeps the reading place of a body until a working place is free', async () => {
      const origin = await doorWith({ placeWaitMs: 2_000, bodyMs: 100 });
      standIn.holdAnswers();
      const running = Array.from({ length: 4 }, () => send(origin, ITEMS));
      await until(() => standIn.seen.length === 4, 'four calls');
      // Read, and waiting for a working place.
      const waiting = Array.from({ length: 4 }, () => send(origin, ITEMS));
      await sleep(100);
      // Its body is not read yet, so the time for the body has not begun.
      const next = sendPart(origin);
      await sleep(250);
      next.request.end(']}');
      standIn.releaseAll();
      expect(await next.answer).to.equal(200);
      await Promise.all([...running, ...waiting]);
    });

    it('takes no place for a body whose length is already too large', async () => {
      const origin = await doorWith({ placeWaitMs: 100 });
      const slow = Array.from({ length: 4 }, () => sendPart(origin));
      await sleep(50);
      const answer = await send(origin, ITEMS, {
        body: '{}',
        headers: { 'content-length': String(8 * MB + 1) },
      });
      expect(answer.status).to.equal(413);
      for (const sent of slow) sent.request.destroy();
    });

    it('gives a removal its own, shorter time for the body', async () => {
      const origin = await doorWith({ bodyMs: 30_000, urgentBodyMs: 20 });
      for (const sub of ['/delete', '/items/access', '/access/changes']) {
        const urgent = sendPart(origin, at(sub));
        expect(await urgent.answer, sub).to.equal(408);
        urgent.request.destroy();
      }
    });

    it('cuts off a sender that goes on after its answer', async () => {
      const origin = await doorWith({ bodyMs: 50, unreadBodyGraceMs: 200 });
      const agent = new http.Agent({ keepAlive: true });
      const request = http.request(`${origin}${ITEMS}`, {
        method: 'POST',
        agent,
        headers: {
          authorization: `Bearer ${token()}`,
          'content-type': 'application/json',
        },
      });
      request.on('response', (res) => res.resume());
      let closed = false;
      request.on('error', () => undefined);
      request.on('socket', (socket) =>
        socket.on('close', () => (closed = true)),
      );
      const sending = setInterval(() => request.write(' '), 20);
      try {
        await until(() => closed, 'the connection to close');
      } finally {
        clearInterval(sending);
        agent.destroy();
      }
    });

    it('counts both upload routes as uploads: two for an org, four for the process', async () => {
      const origin = await doorWith({ placeWaitMs: 100 });
      standIn.holdAnswers();
      const upload = (orgId: string, source: string, sub = '/uploads') =>
        send(origin, `/api/v1/connectors/${source}/ingest${sub}`, {
          token: token({ orgId }),
        });
      const running = [
        upload('org-1', 'a'),
        upload('org-1', 'b', '/uploads/complete'),
      ];
      await until(() => standIn.seen.length === 2, 'two uploads');
      expect((await upload('org-1', 'c')).status).to.equal(503);
      expect((await upload('org-1', 'c', '/uploads/complete')).status).to.equal(
        503,
      );
      running.push(upload('org-2', 'a'), upload('org-2', 'b'));
      await until(() => standIn.seen.length === 4, 'four uploads');
      expect((await upload('org-3', 'a')).status).to.equal(503);
      running.push(send(origin, ITEMS));
      await until(() => standIn.seen.length === 5, 'an ordinary call');
      standIn.releaseAll();
      await Promise.all(running);
    });

    it('frees the reading place at once when a caller waiting for a working place hangs up', async () => {
      const origin = await doorWith({ placeWaitMs: 30_000, bodyMs: 100 });
      standIn.holdAnswers();
      const running = Array.from({ length: 4 }, () => send(origin, ITEMS));
      await until(() => standIn.seen.length === 4, 'four calls');
      const waiting = Array.from({ length: 4 }, () => {
        const sent = sendPart(origin);
        sent.request.end(']}');
        return sent.request;
      });
      await sleep(100);
      for (const client of waiting) client.destroy();
      await sleep(100);
      // It gets a reading place, so its own time for the body runs out. Without one the answer is 503.
      const next = sendPart(origin);
      expect(await next.answer).to.equal(408);
      next.request.destroy();
      standIn.releaseAll();
      await Promise.all(running);
    });

    it('forgets a caller who hangs up while waiting for a reading place', async () => {
      const origin = await doorWith({ placeWaitMs: 30_000, bodyMs: 30_000 });
      const slow = Array.from({ length: 4 }, () => sendPart(origin));
      await sleep(100);
      // As many as an org may have waiting.
      const waiting = Array.from({ length: 12 }, () => sendPart(origin));
      await sleep(100);
      for (const sent of waiting) sent.request.destroy();
      await sleep(100);
      const next = send(origin, ITEMS);
      await sleep(100);
      slow[0]!.request.destroy();
      expect((await next).status).to.equal(200);
      for (const sent of slow) sent.request.destroy();
    });

    it('refuses at once what an org may not have waiting, and still lets a removal wait', async () => {
      const origin = await doorWith({ placeWaitMs: 30_000, bodyMs: 30_000 });
      // Four hold the org's reading places, twelve wait.
      const slow = Array.from({ length: 16 }, () => sendPart(origin));
      await sleep(200);
      let answered = 0;
      for (const sent of slow)
        void sent.answer.then(
          () => (answered += 1),
          () => undefined,
        );
      const over = await send(origin, ITEMS);
      // At once: had it waited for a place, the twelve ahead of it would have run out of time first.
      expect(answered, 'answered before it').to.equal(0);
      expect(over.status).to.equal(503);
      expect(over.json.error.reasonCode).to.equal('server_busy');
      expect(over.headers['retry-after']).to.match(/^\d+$/);
      expect((await send(origin, at('/delete'))).status).to.equal(200);
      const other = await send(origin, ITEMS, {
        token: token({ orgId: 'org-2' }),
      });
      expect(other.status).to.equal(200);
      for (const sent of slow) sent.request.destroy();
    });

    it('gives the place back when the service does not answer in time', async () => {
      const origin = await doorWith({ gatewayMs: 50, placeWaitMs: 100 });
      standIn.holdAnswers();
      for (let round = 0; round < 3; round += 1) {
        const answers = await Promise.all(
          Array.from({ length: 4 }, () => send(origin, ITEMS)),
        );
        expect(answers.map((answer) => answer.status)).to.deep.equal([
          504, 504, 504, 504,
        ]);
      }
      expect(standIn.seen).to.have.length(12);
    });
  });

  it('has a route for every push path of the API spec, and no other', () => {
    const spec = yaml.load(
      fs.readFileSync(
        path.resolve(
          __dirname,
          '../../../src/modules/api-docs/pipeshub-openapi.yaml',
        ),
        'utf8',
      ),
    ) as { paths: Record<string, Record<string, unknown>> };
    const specified = Object.entries(spec.paths).flatMap(([route, methods]) => {
      const sub = /^\/connectors\/\{connectorId\}\/ingest(\/.*)?$/.exec(route);
      if (!sub) return [];
      return ['get', 'post', 'put', 'delete', 'patch']
        .filter((method) => method in methods)
        .map((method) => `${method} ${(sub[1] ?? '').replace(/\{(\w+)\}/g, ':$1')}`);
    });
    expect(
      INGEST_ROUTES.map(([method, sub]) => `${method} ${sub}`),
    ).to.have.members(specified);
  });

  describe('the admin door', () => {
    let origin: string;
    let app: express.Express;
    const bearer = (): string =>
      token({ userId: 'admin-1', kind: 'session', scope: 'connector:write' });

    beforeEach(async () => {
      sandbox.stub(feature, 'isCustomSourcesEnabled').resolves(true);
      ({ origin, app } = await application());
    });

    /** Every route of the running app under either door that may take a body. */
    const bodyRoutes = (): Array<[string, string]> => {
      const found: Array<[string, string]> = [];
      const walk = (stack: any[]): void => {
        for (const layer of stack) {
          if (layer.handle?.stack) walk(layer.handle.stack);
          const route = layer.route;
          if (!route || !String(route.path).includes('/ingest')) continue;
          for (const method of ['post', 'put', 'patch', 'delete']) {
            if (route.methods[method] && !route.methods._all) {
              found.push([method.toUpperCase(), String(route.path)]);
            }
          }
        }
      };
      walk((app as any)._router.stack);
      return found;
    };

    const target = (route: string): string =>
      (route.startsWith('/:') ? `/api/v1/connectors${route}` : route)
        .replace(':connectorId', 'source-1')
        .replace(':clientId', 'c-1');

    it('takes every body of either door by the one entrance, unparsed and within its size', async () => {
      const routes = bodyRoutes();
      const admin = routes.filter(([, route]) => route.includes('/ingest-admin'));
      expect(admin).to.have.length(
        ADMIN_ROUTES.filter(([method]) => method !== 'get').length,
      );
      expect(routes.length - admin.length).to.equal(
        INGEST_ROUTES.filter(([method]) => method !== 'get').length,
      );
      // Twice the same name and odd spacing: a parser on the way would not leave them.
      const raw = '{ "a": 1.50,"a": 2 }';
      for (const [method, route] of routes) {
        const pushes = !route.includes('/ingest-admin');
        const name = `${method} ${route}`;
        standIn.seen.length = 0;
        const sent = await send(origin, target(route), {
          method,
          token: pushes ? undefined : bearer(),
          body: raw,
        });
        expect(sent.status, name).to.equal(200);
        expect(standIn.seen[0]!.body.toString(), name).to.equal(raw);
        const over = await send(origin, target(route), {
          method,
          token: pushes ? undefined : bearer(),
          body: Buffer.alloc(8 * MB + 1, 'a'),
        });
        expect(over.status, name).to.equal(413);
        expect(standIn.seen, name).to.have.length(1);
      }
    });

    it('counts an admin call with the limiter and plug-ins of every other route', async () => {
      order.length = 0;
      await send(origin, '/api/v1/connectors/source-1/ingest-admin/readers', {
        token: bearer(),
        body: '{}',
      });
      expect(order).to.deep.equal(['plugin parsed=false']);
    });

    it('holds a place while a slow body is read, four of an org at once', async () => {
      const path = '/api/v1/connectors/source-1/ingest-admin/readers';
      const slow = [1, 2, 3, 4].map(() => sendPart(origin, path, bearer()));
      await new Promise((resolve) => setTimeout(resolve, 200));
      const fifth = send(origin, path, { token: bearer(), body: '{}' });
      await new Promise((resolve) => setTimeout(resolve, 300));
      expect(standIn.seen, 'the fifth waits for a place').to.have.length(0);
      slow[0]!.request.destroy();
      expect((await fifth).status).to.equal(200);
      for (const one of slow) one.request.destroy();
    });
  });
});
