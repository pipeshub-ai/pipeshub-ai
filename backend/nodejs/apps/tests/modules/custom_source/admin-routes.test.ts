/// <reference types="mocha" />
/**
 * The admin routes of a custom source in the Node backend: a pass-through to the
 * connectors service for a person signed in. Who is an admin of what, the
 * connectors service decides.
 */
import 'reflect-metadata';
import { expect } from 'chai';
import express from 'express';
import http from 'http';
import { AddressInfo } from 'net';
import { Container } from 'inversify';
import { UnauthorizedError } from '../../../src/libs/errors/http.errors';
import { ErrorMiddleware } from '../../../src/libs/middlewares/error.middleware';
import {
  makeOrgContext,
  runWithOrgContext,
} from '../../../src/libs/context/orgContext';
import { onGraphStore } from '../../helpers/graph-store';
import { createAdminRouter } from '../../../src/modules/custom_source/admin.routes';
import {
  explainRateLimiter,
  explainRateLimiterOnceReady,
} from '../../../src/modules/tokens_manager/routes/connectors.routes';

interface Seen {
  method: string;
  url: string;
  headers: http.IncomingHttpHeaders;
  body: string;
}

const BASE = '/api/v1/connectors/src-1/ingest-admin';

/** Every route, with a body where it takes one. */
const ROUTES: Array<[string, string, string?]> = [
  ['GET', '/settings'],
  ['PUT', '/settings', '{"itemsPerSource":5}'],
  ['GET', '/problems'],
  ['GET', '/held-emails'],
  ['POST', '/readers', '{"entity":"item","id":"a"}'],
  ['POST', '/explain', '{"email":"dana@acme.com","entity":"item","id":"a"}'],
  ['POST', '/reopen', '{}'],
  ['POST', '/held-emails/confirm', '{"email":"dana@acme.com"}'],
  [
    'POST',
    '/credentials/ingest-1/revoke-and-close',
    '{"since":"2026-12-20T00:00:00Z"}',
  ],
];

describe('custom source admin routes', function () {
  this.timeout(30_000);
  onGraphStore('neo4j');

  let base: string;
  let seen: Seen[];
  let enabled: boolean;
  let answer: {
    status: number;
    headers?: Record<string, string>;
    body: unknown;
  };
  let admins = 0;
  const servers: http.Server[] = [];

  const listen = async (server: http.Server): Promise<string> => {
    servers.push(server);
    await new Promise<void>((resolve) =>
      server.listen(0, '127.0.0.1', resolve),
    );
    return `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
  };

  beforeEach(async () => {
    seen = [];
    enabled = true;
    answer = { status: 200, body: { ok: true } };
    // A new admin each time: the explain limit is counted per person.
    const userId = `admin-${String(++admins)}`;
    const python = await listen(
      http.createServer((req, res) => {
        const chunks: Buffer[] = [];
        req.on('data', (chunk: Buffer) => chunks.push(chunk));
        req.on('end', () => {
          seen.push({
            method: String(req.method),
            url: String(req.url),
            headers: req.headers,
            body: Buffer.concat(chunks).toString('utf8'),
          });
          res.writeHead(answer.status, {
            'content-type': 'application/json',
            ...answer.headers,
          });
          res.end(JSON.stringify(answer.body));
        });
      }),
    );
    const app = express();
    app.use(
      '/api/v1/connectors',
      createAdminRouter({
        // As in the app: ahead of the body parsers.
        guards: [],
        enabled: async () => enabled,
        authenticate: (req: any, _res, next) => {
          const who = req.headers.authorization;
          if (!who) return next(new UnauthorizedError('Sign in.'));
          req.user = {
            userId,
            orgId: 'org-1',
            isOAuth: who === 'Bearer token',
          };
          runWithOrgContext(
            makeOrgContext({
              orgId: 'org-1',
              userId,
              kind: 'user',
              source: 'jwt',
            }),
            next,
          );
        },
        connectorUrl: () => python,
        explainLimiter: explainRateLimiter(new Container()),
      }),
    );
    app.use(ErrorMiddleware.handleError());
    base = await listen(http.createServer(app as http.RequestListener));
  });

  afterEach(() => {
    for (const server of servers.splice(0)) {
      server.closeAllConnections();
      server.close();
    }
  });

  const send = async (
    method: string,
    path: string,
    body?: string,
    headers: Record<string, string> = {},
  ): Promise<{ status: number; etag: string | null; body: any }> => {
    const response = await fetch(base + path, {
      method,
      headers: {
        authorization: 'Bearer session',
        ...(body === undefined ? {} : { 'content-type': 'application/json' }),
        ...headers,
      },
      body,
    });
    const text = await response.text();
    return {
      status: response.status,
      etag: response.headers.get('etag'),
      body: text ? JSON.parse(text) : undefined,
    };
  };

  for (const [method, sub, body] of ROUTES) {
    it(`passes ${method} ${sub} on as it came`, async () => {
      const got = await send(method, BASE + sub, body, { 'if-match': '"3"' });

      expect(got.status).to.equal(200);
      expect(got.body).to.deep.equal({ ok: true });
      expect(seen).to.have.length(1);
      expect(seen[0]).to.include({ method, url: BASE + sub });
      expect(seen[0]!.headers.authorization).to.equal('Bearer session');
      expect(seen[0]!.headers['if-match']).to.equal('"3"');
      expect(seen[0]!.body).to.equal(body ?? '');
    });

    it(`asks nothing for ${method} ${sub} without a person signed in`, async () => {
      const statuses = [
        (await send(method, BASE + sub, body, { authorization: '' })).status,
        (
          await send(method, BASE + sub, body, {
            authorization: 'Bearer token',
          })
        ).status,
      ];
      statuses.push(
        (await send(method, BASE.replace('src-1', 'a%20b') + sub, body)).status,
      );

      expect(statuses).to.deep.equal([401, 403, 404]);
      expect(seen).to.have.length(0);
    });

    const changes = [
      'PUT /settings',
      'POST /reopen',
      'POST /held-emails/confirm',
    ].includes(`${method} ${sub}`);
    it(`${changes ? 'refuses' : 'still passes on'} ${method} ${sub} on a graph store custom sources are not offered on`, async () => {
      process.env.DATA_STORE = 'arangodb';
      for (enabled of [true, false]) {
        const got = await send(method, BASE + sub, body, { 'if-match': '"3"' });
        expect(got.status).to.equal(changes ? 409 : 200);
        if (changes) {
          expect(got.body.error.message).to.equal('Custom sources are not supported on ArangoDB yet.');
          expect(JSON.stringify(got.body)).to.include('"reasonCode":"not_supported_yet"');
        }
      }
      expect(seen).to.have.length(changes ? 0 : 2);
      expect((await send(method, BASE + sub, body, { authorization: '' })).status).to.equal(401);
    });

    it(`${changes ? 'refuses' : 'still passes on'} ${method} ${sub} with custom sources off`, async () => {
      enabled = false;

      const { status } = await send(method, BASE + sub, body);

      expect([status === 404, seen.length]).to.deep.equal(
        changes ? [true, 0] : [false, 1],
      );
    });
  }

  it('passes the page asked for on', async () => {
    await send('GET', `${BASE}/held-emails?limit=2&cursor=abc%3D`);

    expect(seen[0]!.url).to.equal(`${BASE}/held-emails?limit=2&cursor=abc%3D`);
  });

  it('gives the tag of the settings to the caller', async () => {
    answer = {
      status: 200,
      headers: { etag: '"7"' },
      body: { itemsPerSource: 7 },
    };

    expect((await send('GET', `${BASE}/settings`)).etag).to.equal('"7"');
  });

  for (const [status, reasonCode] of [
    [400, 'invalid_request'],
    [404, 'not_found'],
    [409, 'not_supported_yet'],
    [412, 'settings_changed'],
    [428, 'if_match_required'],
    [503, 'server_busy'],
  ] as const) {
    it(`answers ${String(status)} ${reasonCode} as the service did`, async () => {
      answer = { status, body: { detail: { reasonCode, message: 'No.' } } };

      const got = await send('PUT', `${BASE}/settings`, '{"itemsPerSource":5}');

      expect(got.status).to.equal(status);
      expect(JSON.stringify(got.body)).to.contain(reasonCode);
    });
  }

  it('tells the browser that saving the settings met a busy source, and when to try again', async () => {
    answer = {
      status: 503,
      headers: { 'retry-after': '1' },
      body: {
        detail: {
          reasonCode: 'server_busy',
          message: 'The source is busy. Try again.',
        },
      },
    };

    const got = await fetch(`${base}${BASE}/settings`, {
      method: 'PUT',
      headers: {
        authorization: 'Bearer session',
        'content-type': 'application/json',
      },
      body: '{"itemsPerSource":5}',
    });

    expect(got.status).to.equal(503);
    expect(got.headers.get('retry-after')).to.equal('1');
    expect(JSON.parse(await got.text())).to.deep.equal({
      error: {
        code: 'HTTP_SERVICE_UNAVAILABLE',
        // Of another service's 503 only the code is passed on, not its words.
        message:
          'This part of PipesHub is briefly unavailable. Please try again in 1 second.',
        reasonCode: 'server_busy',
      },
    });
  });

  for (const path of ['/readers', '/explain']) {
    it(`sends the ids of ${path} unchanged, markup-like ones too`, async () => {
      const body = '{"email":"a@x.com","entity":"item","id":"a<b>c </b>"}';

      await send('POST', BASE + path, body);

      expect(seen[0]!.body).to.equal(body);
    });
  }

  it('counts explain against one limit for each admin', async () => {
    const statuses: number[] = [];
    for (let i = 0; i < 31; i += 1) {
      statuses.push((await send('POST', `${BASE}/explain`, '{}')).status);
    }

    expect(statuses.filter((s) => s === 429)).to.have.length(1);
    expect(statuses[30]).to.equal(429);
    expect((await send('POST', `${BASE}/readers`, '{}')).status).to.equal(200);
  });

  it('counts it with the connector explain route, on a limiter made before its container', async () => {
    const container = new Container();
    const late: { container?: Container } = {};
    const app = express();
    const signedIn = (req: any, _res: unknown, next: () => void): void => {
      req.user = { userId: 'both-doors', orgId: 'org-1' };
      next();
    };
    // The admin door, mounted before there is a container, as in the app.
    const early = explainRateLimiterOnceReady(() => late.container!);
    app.post('/admin-door', signedIn, early, (_req, res) => {
      res.end();
    });
    late.container = container;
    app.post('/connector-door', signedIn, explainRateLimiter(container), (_req, res) => {
      res.end();
    });
    app.use(ErrorMiddleware.handleError());
    const at = await listen(http.createServer(app as http.RequestListener));
    const ask = async (path: string): Promise<number> =>
      (await fetch(`${at}${path}`, { method: 'POST' })).status;

    for (let i = 0; i < 15; i += 1) {
      expect(await ask('/admin-door')).to.equal(200);
      expect(await ask('/connector-door')).to.equal(200);
    }

    expect(await ask('/admin-door')).to.equal(429);
    expect(await ask('/connector-door')).to.equal(429);
  });
});
