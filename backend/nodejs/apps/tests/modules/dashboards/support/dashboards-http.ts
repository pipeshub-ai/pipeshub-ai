/**
 * The dashboards API as the app serves it: request context, access line, body parser, markup filter, the switch, the router and
 * the error middleware, in front of a query service that is a server of the test. Who signs in is the caller's choice.
 */
import http from 'node:http';
import type { AddressInfo } from 'node:net';
import express, { type NextFunction, type Request, type Response } from 'express';
import { Container } from 'inversify';
import { makeOrgContext, runWithOrgContext } from '../../../../src/libs/context/orgContext';
import { UnauthorizedError } from '../../../../src/libs/errors/http.errors';
import { addUpstreams } from '../../../../src/libs/http/upstream-call';
import { accessLog } from '../../../../src/libs/middlewares/access-log.middleware';
import { ErrorMiddleware } from '../../../../src/libs/middlewares/error.middleware';
import { requestContextMiddleware } from '../../../../src/libs/middlewares/request.context';
import { xssSanitizationMiddleware } from '../../../../src/libs/middlewares/xss-sanitization.middleware';
import { createArtifactsRouter } from '../../../../src/modules/artifacts/routes/artifacts.routes';
import { noStoreForRefusedBodies, whenDashboardsAreOn } from '../../../../src/modules/dashboards/feature';
import { createDashboardsRouter, DASHBOARDS_API_PREFIX } from '../../../../src/modules/dashboards/routes/dashboards.routes';
import { CONVERSATION_TYPES } from '../../../../src/modules/enterprise_search/services/conversation/conversation.types';
import { markingGuards } from '../../enterprise_search/helpers/guarded-chat';

export const ARTIFACTS_API_PREFIX = '/api/v1/artifacts';

export type Json = Record<string, any>;
export interface Answer {
  status: number;
  body: any;
  text: string;
  headers: http.IncomingHttpHeaders;
}
/** Sent as it is. */
export class RawBody {
  constructor(readonly text: string) {}
}
/** What the query service was asked. */
export interface Asked {
  path: string;
  headers: http.IncomingHttpHeaders;
  body: any;
}
export interface TileAnswer {
  /** The connection ends without an answer. */
  dropped?: true;
  status?: number;
  /** A `RawBody` is sent as it is, JSON or not. */
  body?: unknown;
  headers?: Record<string, string>;
}

const listen = (handler: http.RequestListener): Promise<http.Server> =>
  new Promise((resolve) => {
    const server = http.createServer(handler).listen(0, '127.0.0.1', () => resolve(server));
  });
const urlOf = (server: http.Server): string => `http://127.0.0.1:${String((server.address() as AddressInfo).port)}`;

/** Signs in as whoever `x-as` says (the fields of `req.user` as JSON); without it, nobody. */
export const authenticateAsSaid = (req: Request, _res: Response, next: NextFunction): void => {
  const said = req.header('x-as');
  if (!said) {
    next(new UnauthorizedError('No token provided'));
    return;
  }
  const user = JSON.parse(said) as { orgId: string; userId: string };
  (req as unknown as { user: object }).user = user;
  runWithOrgContext(makeOrgContext({ orgId: user.orgId, userId: user.userId, kind: 'user', source: 'jwt' }), next);
};

export class DashboardsHttp {
  readonly asked: Asked[] = [];
  /** What the query service answers next. */
  answer: (asked: Asked) => TileAnswer | Promise<TileAnswer> = () => ({ body: { tiles: [] } });
  private servers: http.Server[] = [];
  private base = '';

  async start(authMiddleware: object = { authenticate: authenticateAsSaid }, available = true): Promise<void> {
    const tiles = await listen((req, res) => {
      const chunks: Buffer[] = [];
      req.on('data', (c: Buffer) => chunks.push(c));
      req.on('end', () => {
        const asked = { path: req.url ?? '', headers: req.headers, body: JSON.parse(Buffer.concat(chunks).toString() || 'null') };
        this.asked.push(asked);
        void Promise.resolve(this.answer(asked)).then(({ status = 200, body = {}, headers = {}, dropped }) => {
          if (dropped) {
            req.socket.destroy();
            return;
          }
          res.writeHead(status, { 'content-type': 'application/json', ...headers }).end(body instanceof RawBody ? body.text : JSON.stringify(body));
        });
      });
    });
    const container = new Container();
    container.bind('AuthMiddleware').toConstantValue(authMiddleware);
    container.bind('AppConfig').toConstantValue({ aiBackend: urlOf(tiles) });
    container.bind(CONVERSATION_TYPES.ConversationGuards).toConstantValue(markingGuards());
    addUpstreams({ query: [urlOf(tiles)] });
    const app = express();
    app.use(requestContextMiddleware);
    app.use(accessLog());
    app.use(express.json({ limit: '10mb' }));
    app.use(DASHBOARDS_API_PREFIX, noStoreForRefusedBodies(available));
    app.use((req, res, next) => xssSanitizationMiddleware(req, res, next, available));
    app.use(DASHBOARDS_API_PREFIX, whenDashboardsAreOn(createDashboardsRouter(container), available));
    // where a report is opened, whether dashboards are on or not
    app.use(ARTIFACTS_API_PREFIX, createArtifactsRouter(container));
    // as the app answers an address it does not know
    app.use((req, res) => {
      res.status(404).json({ error: { code: 'NOT_FOUND', message: `Cannot ${req.method} ${req.path}` } });
    });
    app.use(ErrorMiddleware.handleError());
    const server = await listen((req, res) => void app(req, res));
    this.base = urlOf(server);
    this.servers = [tiles, server];
  }

  async stop(): Promise<void> {
    await Promise.all(
      this.servers.map(
        (s) =>
          new Promise<void>((resolve) => {
            s.closeAllConnections();
            s.close(() => resolve());
          }),
      ),
    );
  }

  /** `path` below the API's prefix. */
  call(method: string, path: string, headers: Record<string, string>, body?: unknown, prefix = DASHBOARDS_API_PREFIX): Promise<Answer> {
    return new Promise((resolve, reject) => {
      const req = http.request(
        `${this.base}${prefix}${path}`,
        { method, agent: false, headers: { ...(body === undefined ? {} : { 'content-type': 'application/json' }), ...headers } },
        (res) => {
          const chunks: Buffer[] = [];
          res.on('data', (c: Buffer) => chunks.push(c));
          res.on('end', () => {
            const text = Buffer.concat(chunks).toString();
            resolve({ status: res.statusCode ?? 0, text, body: text ? JSON.parse(text) : undefined, headers: res.headers });
          });
        },
      );
      req.on('error', reject);
      req.end(body === undefined ? undefined : body instanceof RawBody ? body.text : JSON.stringify(body));
    });
  }
}

/** An error body without what differs from request to request. */
export const refusalOf = ({ status, body }: Answer): Json => {
  const error = Object.entries((body?.error ?? {}) as Json).filter(([name]) => name !== 'requestId' && name !== 'metadata');
  return { status, ...Object.fromEntries(error) };
};

export interface Operation {
  method: string;
  path: string;
  body?: unknown;
  /** Only a person in the app may ask. */
  appOnly?: true;
  /** It counts, or says what is counted. */
  records?: true;
  /** About who reads it: for the owner, or with `admin` for an administrator. */
  sharing?: 'owner' | 'admin';
}

/** Every operation of the API on one dashboard; `person` is somebody it can be shared with. */
export const OPERATIONS = (id: string, definition: unknown, person = id): Operation[] => {
  const people = { version: 1, shareRevision: 0, people: [person] };
  return [
    { method: 'GET', path: '/capabilities', records: true },
    { method: 'GET', path: '' },
    { method: 'POST', path: '', body: { definition }, appOnly: true },
    { method: 'POST', path: '/preview', body: { definition, timezone: 'UTC' }, records: true },
    { method: 'GET', path: `/${id}?timezone=UTC` },
    { method: 'POST', path: `/${id}/results`, body: { version: 1, timezone: 'UTC', tiles: ['t1'] }, records: true },
    { method: 'POST', path: `/${id}/snapshots`, body: { version: 1, timezone: 'UTC' }, appOnly: true },
    { method: 'POST', path: `/${id}/copy`, body: { version: 1 }, appOnly: true },
    { method: 'POST', path: `/${id}/take-out-unseen`, body: { version: 1, shareRevision: 0 }, appOnly: true },
    { method: 'GET', path: `/${id}/versions` },
    { method: 'PUT', path: `/${id}`, body: { version: 1, shareRevision: 0, definition }, appOnly: true },
    // Saved by the line before, where the asker may save.
    { method: 'POST', path: `/${id}/restore`, body: { version: 2, shareRevision: 0, restore: 1 }, appOnly: true },
    { method: 'POST', path: `/${id}/share`, body: people, appOnly: true, sharing: 'owner' },
    { method: 'POST', path: `/${id}/unshare`, body: people, appOnly: true, sharing: 'owner' },
    { method: 'POST', path: `/${id}/admin-unshare`, appOnly: true, sharing: 'admin' },
    { method: 'GET', path: `/admin/shared?owner=${person}`, appOnly: true, sharing: 'admin' },
    { method: 'DELETE', path: `/${id}`, appOnly: true },
  ];
};
