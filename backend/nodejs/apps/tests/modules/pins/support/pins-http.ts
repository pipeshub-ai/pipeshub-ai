/**
 * The pins API as the app serves it: request context, access line, body parser, markup filter, the switch, the router and the
 * error middleware, in front of a connectors service that is a server of the test.
 */
import http from 'node:http';
import type { AddressInfo } from 'node:net';
import express from 'express';
import { Container } from 'inversify';
import { setDashboardSharing } from '../../../../src/libs/edition/dashboard-sharing';
import { addUpstreams } from '../../../../src/libs/http/upstream-call';
import { accessLog } from '../../../../src/libs/middlewares/access-log.middleware';
import { ErrorMiddleware } from '../../../../src/libs/middlewares/error.middleware';
import { requestContextMiddleware } from '../../../../src/libs/middlewares/request.context';
import { xssSanitizationMiddleware } from '../../../../src/libs/middlewares/xss-sanitization.middleware';
import { whenDashboardsAreOn } from '../../../../src/modules/dashboards/feature';
import { createPinsRouter, PINS_API_PREFIX } from '../../../../src/modules/pins/routes/pins.routes';
import { authenticateAsSaid, type Answer } from '../../dashboards/support/dashboards-http';

export type FileState = 'open' | 'closed' | 'gone';
export interface StoredFile {
  state: FileState;
  name: string;
}

/** Files as the connectors service has them: it leaves out a closed one as a missing one. */
export class ConnectorsStandIn {
  readonly files = new Map<string, StoredFile>();
  /** What was asked, in order. */
  readonly asked: Array<{ path: string; authorization?: string; ids: string[] }> = [];
  /** How it answers: as it should, with this status and body, or not at all. */
  open: 'works' | 'silent' | { status: number; body: unknown } = 'works';
  private server?: http.Server;

  async start(): Promise<string> {
    this.server = await listen((req, res) => {
      const chunks: Buffer[] = [];
      req.on('data', (c: Buffer) => chunks.push(c));
      req.on('end', () => {
        const { authorization } = req.headers;
        const path = req.url ?? '';
        const say = (status: number, body: unknown): void => void res.writeHead(status, { 'content-type': 'application/json' }).end(JSON.stringify(body));
        if (req.method !== 'POST' || path !== '/api/v1/artifacts/open') return say(404, { detail: 'Not Found' });
        const { artifactIds: ids } = JSON.parse(Buffer.concat(chunks).toString()) as { artifactIds: string[] };
        this.asked.push({ path, authorization, ids });
        if (this.open === 'silent') return req.socket.destroy();
        if (this.open !== 'works') return say(this.open.status, this.open.body);
        const open = ids.filter((id) => this.files.get(id)?.state === 'open');
        return say(200, { open: open.map((id) => ({ artifactId: id, name: this.files.get(id)?.name, artifactType: 'IMAGE', mimeType: 'image/png' })) });
      });
    });
    return urlOf(this.server);
  }

  stop(): Promise<void> {
    return this.server ? close(this.server) : Promise.resolve();
  }
}

const listen = (handler: http.RequestListener): Promise<http.Server> =>
  new Promise((resolve) => {
    const server = http.createServer(handler).listen(0, '127.0.0.1', () => resolve(server));
  });
const urlOf = (server: http.Server): string => `http://127.0.0.1:${String((server.address() as AddressInfo).port)}`;
const close = (server: http.Server): Promise<void> =>
  new Promise((resolve) => {
    server.closeAllConnections();
    server.close(() => resolve());
  });

export class PinsHttp {
  readonly connectors = new ConnectorsStandIn();
  private server?: http.Server;

  /** `answerAfterMs`: no answer comes sooner. */
  async start(authMiddleware: object = { authenticate: authenticateAsSaid }, available = true, answerAfterMs = 0): Promise<void> {
    setDashboardSharing({ available: () => Promise.resolve(true) });
    const connectorBackend = await this.connectors.start();
    addUpstreams({ connector: [connectorBackend] });
    const container = new Container();
    container.bind('AuthMiddleware').toConstantValue(authMiddleware);
    container.bind('AppConfig').toConstantValue({ connectorBackend });
    const app = express();
    app.use(requestContextMiddleware);
    app.use(accessLog());
    app.use(express.json());
    app.use(xssSanitizationMiddleware);
    app.use(PINS_API_PREFIX, whenDashboardsAreOn(createPinsRouter(container, answerAfterMs), available));
    app.use((req, res) => {
      res.status(404).json({ error: { code: 'NOT_FOUND', message: `Cannot ${req.method} ${req.path}` } });
    });
    app.use(ErrorMiddleware.handleError());
    this.server = await listen((req, res) => void app(req, res));
  }

  async stop(): Promise<void> {
    setDashboardSharing();
    await this.connectors.stop();
    if (this.server) await close(this.server);
  }

  /** `path` below the API's prefix. */
  async call(method: string, path: string, headers: Record<string, string>, body?: unknown): Promise<Answer> {
    const res = await fetch(`${urlOf(this.server!)}${PINS_API_PREFIX}${path}`, {
      method,
      headers: { ...headers, connection: 'close', ...(body === undefined ? {} : { 'content-type': 'application/json' }) },
      ...(body === undefined ? {} : { body: JSON.stringify(body) }),
    });
    const text = await res.text();
    return { status: res.status, text, body: text ? JSON.parse(text) : undefined, headers: Object.fromEntries(res.headers) };
  }
}

/** Every operation of the API; the item is a dashboard's or a file's `kind/id`. */
export const PIN_OPERATIONS = (item: string): Array<{ method: string; path: string }> => [
  { method: 'GET', path: '' },
  { method: 'PUT', path: `/${item}` },
  { method: 'DELETE', path: `/${item}` },
];

/** Pins kept in memory, for tests that are not about the store. */
export { MemoryPins } from './memory-pins';
