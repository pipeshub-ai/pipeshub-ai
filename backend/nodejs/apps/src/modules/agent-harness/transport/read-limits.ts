import http from 'http';
import type { Socket } from 'net';

/**
 * Request-read bounds for an HTTP listener (SEC-DOS-04, C6.40). Node closes a
 * connection whose request head is not in within `headersTimeoutMs`, or whose
 * whole request is not in within `requestTimeoutMs`, of its first byte; it checks
 * every `checkIntervalMs`, so a slow client is closed within the bound plus one
 * interval. Only the request is timed: a response (an SSE stream, a download) may
 * last as long as it likes once the request is in. `connectionsCheckingInterval`
 * is fixed when the server is made, which is why servers are made here.
 */
export interface HttpReadLimits {
  headersTimeoutMs: number;
  requestTimeoutMs: number;
  /**
   * A longer request bound that a route can give its own request with
   * `allowLongRequest` (an upload on a slow link). Every other request keeps
   * `requestTimeoutMs`. Only `boundedServer` applies it.
   */
  longRequestTimeoutMs?: number;
  keepAliveTimeoutMs: number;
  checkIntervalMs: number;
  maxConnections?: number;
}

/**
 * Python services reuse pooled connections to the public listener for up to 4s after
 * they *process* a response, and a busy event loop can get there seconds late.
 * Node's 5s keep-alive default closed sockets they were about to reuse ("Can not
 * write request body" on record uploads). The request bounds are Node's own
 * defaults (5 minutes to send a request, checked every 30 s), stated so a slow
 * client is closed by a choice rather than by luck (SEC-DOS-04): an upload may
 * take up to 5 minutes, and a response (SSE, a download) is never timed.
 */
const PUBLIC_KEEP_ALIVE_TIMEOUT_MS = 65_000;
export const PUBLIC_READ_LIMITS: HttpReadLimits = {
  keepAliveTimeoutMs: PUBLIC_KEEP_ALIVE_TIMEOUT_MS,
  headersTimeoutMs: PUBLIC_KEEP_ALIVE_TIMEOUT_MS + 1_000,
  requestTimeoutMs: 300_000,
  // An upload route (`allowLongRequest`, after sign-in) gets an hour: a 1000 MB
  // file at 0.3 MB/s. In 5 minutes a 1 MB/s link sent under 300 MB (C24).
  longRequestTimeoutMs: 3_600_000,
  checkIntervalMs: 30_000,
};

export function boundedServer(
  handler: (req: http.IncomingMessage, res: http.ServerResponse) => unknown,
  limits: HttpReadLimits,
): http.Server {
  const longest = Math.max(
    limits.requestTimeoutMs,
    limits.longRequestTimeoutMs ?? 0,
  );
  // Node takes `headersTimeout` as an option (and checks it against `requestTimeout` there) though its
  // types do not list it; set later, the default would be checked against a shorter request bound and refused.
  const options: http.ServerOptions & { headersTimeout: number } = {
    headersTimeout: limits.headersTimeoutMs,
    requestTimeout: longest,
    connectionsCheckingInterval: limits.checkIntervalMs,
  };
  if (longest > limits.requestTimeoutMs) {
    // Node has one request bound per server, so it gets the longest and every request is held to the
    // ordinary one here. Made with the request, so it holds before any listener (socket.io's too).
    const ordinaryMs = limits.requestTimeoutMs;
    options.IncomingMessage = class extends http.IncomingMessage {
      constructor(socket: Socket) {
        super(socket);
        boundRequestRead(this, ordinaryMs);
      }
    };
  }
  const server = http.createServer(options, (req, res) => {
    // Express 5 types an app as maybe returning a promise; the app answers its own errors, so nothing waits on it.
    void handler(req, res);
  });
  applyReadLimits(server, limits);
  server.requestTimeout = longest;
  return server;
}

const ordinaryReadBounds = new WeakMap<http.IncomingMessage, NodeJS.Timeout>();

/** Closes `req` as Node does when its request bound passes, unless it is all in within `ms`. */
function boundRequestRead(req: http.IncomingMessage, ms: number): void {
  const timer = setTimeout(() => {
    const socket = req.socket;
    // An upgrade (a WebSocket) is complete once its head is in, so it is never cut here.
    if (req.complete || socket.destroyed) return;
    // A socket with no error listener would throw here; Node's server always adds one.
    if (socket.listenerCount('error') === 0) {
      socket.destroy();
      return;
    }
    // Node's own path for a request timeout: the server's socket error handler answers 408 when
    // nothing was sent yet (or hands it to a 'clientError' listener), then closes the socket.
    socket.emit(
      'error',
      Object.assign(new Error('Request timeout'), {
        code: 'ERR_HTTP_REQUEST_TIMEOUT',
      }),
    );
  }, ms);
  timer.unref();
  ordinaryReadBounds.set(req, timer);
  req.once('close', () => clearTimeout(timer));
}

/**
 * Gives this request the server's long bound (`longRequestTimeoutMs`) to arrive
 * instead of the ordinary one. For upload routes, after authentication, so a
 * caller who is not signed in never holds a connection longer.
 */
export function allowLongRequest(req: http.IncomingMessage): void {
  clearTimeout(ordinaryReadBounds.get(req));
}

/** For a server made elsewhere: every bound but the checking interval, which keeps Node's. */
export function applyReadLimits(
  server: http.Server,
  limits: HttpReadLimits,
): void {
  server.keepAliveTimeout = limits.keepAliveTimeoutMs;
  server.headersTimeout = limits.headersTimeoutMs;
  server.requestTimeout = limits.requestTimeoutMs;
  if (limits.maxConnections !== undefined)
    server.maxConnections = limits.maxConnections;
}

/** Strict, like every harness setting (F3): a value that is not a positive whole number stops the process and names it. */
export function positiveIntegerSetting(
  name: string,
  raw: string | undefined,
  fallback: number,
): number {
  const text = raw?.trim();
  if (text === undefined || text === '') return fallback;
  const value = Number(text);
  if (!Number.isInteger(value) || value <= 0) {
    throw new Error(
      `${name} must be a positive whole number, got ${JSON.stringify(text)}`,
    );
  }
  return value;
}
