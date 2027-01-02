import { NextFunction, Request, RequestHandler, Response } from 'express';
import {
  getRequestContext,
  loggedDuration,
  runWithRequestContext,
} from '../context/request-context';
import { emitPlatformEvent } from '../platform-events';
import { isShownId, Logger } from '../services/logger.service';
import { accessLogLevel } from '../utils/api-path.utils';
import { classifyRequestError, ErrorClass } from '../utils/error-class';
import { classifyCaller, emailDomain } from '../utils/request-client.utils';

const UNMATCHED = 'unmatched';

interface MatchedRoute {
  baseUrl: string;
  params: Record<string, string>;
}

const matched = new WeakMap<Request, MatchedRoute>();
const deepestBase = new WeakMap<Request, string>();
const failures = new WeakMap<Response, ErrorClass>();

/**
 * Express restores `req.baseUrl` and `req.params` once a router hands an error
 * on with `next(err)`, so by the time the error middleware or `close` runs, the
 * mount and the ids are gone. Record them when Express assigns them.
 */
function trackRouting(req: Request): void {
  let route: unknown = req.route;
  Object.defineProperty(req, 'route', {
    configurable: true,
    enumerable: true,
    get: () => route,
    set: (value: unknown) => {
      route = value;
      matched.set(req, { baseUrl: req.baseUrl, params: { ...req.params } });
    },
  });
  let baseUrl = req.baseUrl;
  Object.defineProperty(req, 'baseUrl', {
    configurable: true,
    enumerable: true,
    get: () => baseUrl,
    set: (value: string) => {
      baseUrl = value;
      if (
        typeof value === 'string' &&
        value.length > (deepestBase.get(req)?.length ?? 0)
      ) {
        deepestBase.set(req, value);
      }
    },
  });
}

/** The mount of the route the request matched, also after an error has unwound `req.baseUrl`. */
export function matchedBaseUrl(req: Request): string {
  return matched.get(req)?.baseUrl ?? req.baseUrl;
}

/**
 * The route the request matched, as a template (`/api/v1/kb/:kbId`). A router
 * that answered before any route matched (router-level auth) gives its mount;
 * nothing at all gives `unmatched`.
 * shortcut: a parameterised mount renders its raw value; template it if one is ever added (none today).
 */
export function routeTemplate(req: Request): string {
  const route = req.route as { path?: unknown } | undefined;
  if (route !== undefined) {
    if (typeof route.path !== 'string') return UNMATCHED;
    return `${matchedBaseUrl(req)}${route.path}`;
  }
  const mount = deepestBase.get(req) ?? req.baseUrl;
  return typeof mount === 'string' && mount !== '' ? mount : UNMATCHED;
}

const NOT_AN_ID = '[not an id]';
const MAX_LOGGED_PATH = 256;

/** A request value on a log line: an id as sent, anything else as a marker. */
const forLog = (value: unknown): string =>
  isShownId(value) ? value : NOT_AN_ID;

/**
 * The route params as the matched route saw them, for a log line: an id as
 * sent, anything else (an email, a name, a file path) by its name only.
 */
export function routeParams(req: Request): Record<string, string> {
  const params = matched.get(req)?.params ?? req.params;
  return Object.fromEntries(
    Object.entries(params).map(([name, value]) => [name, forLog(value)]),
  );
}

/**
 * The request's path (mount included, no query) for a log line where no route
 * template exists yet (before routing): each id-shaped segment as sent, any
 * other as `[not an id]`. At most 256 characters, `…` included, cut at a `/`, since
 * every marker is longer than `@`.
 */
export function pathForLog(req: Request): string {
  const shown = `${req.baseUrl}${req.path}`
    .split('/')
    .map((segment) => (segment === '' ? segment : forLog(segment)))
    .join('/');
  if (shown.length <= MAX_LOGGED_PATH) return shown;
  // Whole segments only: a cut-off JWT no longer matches the logger's JWT pattern.
  // The kept part ends at the `/` (index <= MAX - 2), so with `…` the line stays within MAX.
  return `${shown.slice(0, shown.lastIndexOf('/', MAX_LOGGED_PATH - 2) + 1)}…`;
}

/** The error middleware records why the request failed, so the access line says the same. */
export function markRequestError(res: Response, errorClass: ErrorClass): void {
  failures.set(res, errorClass);
}

function requestErrorClass(
  res: Response,
  status: number | undefined,
): ErrorClass | undefined {
  // The error middleware's class wins: a stream that failed midway never finishes either.
  const marked = failures.get(res);
  if (marked !== undefined) return marked;
  if (!res.writableFinished) return 'cancelled';
  return status !== undefined && status >= 400
    ? classifyRequestError(undefined, status)
    : undefined;
}

function logAccess(req: Request, res: Response, started: bigint): void {
  const [path = ''] = req.originalUrl.split('?');
  const status = res.headersSent ? res.statusCode : undefined;
  const level = accessLogLevel(path, status ?? 0);
  if (level === null) return;
  const errorClass = requestErrorClass(res, status);
  // No URL, query, referrer or user agent: the route template says what, and nothing is left to redact.
  Logger.getInstance({ service: 'HttpAccess' })[level]('http.request.end', {
    method: req.method,
    route: routeTemplate(req),
    status,
    ...loggedDuration(Number(process.hrtime.bigint() - started) / 1e6),
    client_ip: req.ip,
    error_class: errorClass,
    outcome: errorClass === undefined ? 'success' : 'failure',
    event_name: 'http.request.end',
  });
}

/** Announces `http.request.completed`, for whoever counts requests. */
function announceCompleted(req: Request, res: Response, started: bigint): void {
  const status = res.headersSent ? res.statusCode : undefined;
  const user = (req as { user?: { orgId?: unknown; email?: unknown } }).user;
  const orgId = getRequestContext()?.orgId ?? user?.orgId;
  emitPlatformEvent('http.request.completed', {
    method: req.method,
    route: routeTemplate(req),
    ...(status !== undefined ? { status } : {}),
    durationSeconds: Number(process.hrtime.bigint() - started) / 1e9,
    outcome:
      requestErrorClass(res, status) === undefined ? 'success' : 'failure',
    ...(typeof orgId === 'string' && orgId !== '' ? { orgId } : {}),
    emailDomain: emailDomain(
      typeof user?.email === 'string' ? user.email : undefined,
    ),
    client:
      getRequestContext()?.client ??
      req.context?.client ??
      classifyCaller(req.headers),
  });
}

/**
 * One `http.request.end` line per request, written when the response closes
 * (finished, failed or aborted; for a stream, when it ends), with the request's
 * context as it stood then: the auth layer adds org and user to it in place.
 * The same moment is announced as the `http.request.completed` platform event,
 * for every request, including the paths that are too noisy to log.
 */
export function accessLog(): RequestHandler {
  return (req: Request, res: Response, next: NextFunction) => {
    const started = process.hrtime.bigint();
    const store = getRequestContext();
    trackRouting(req);
    res.once('close', () => {
      const log = (): void => {
        // In a 'close' listener a throw would be an uncaught exception.
        try {
          logAccess(req, res, started);
        } catch (logFailure) {
          console.error('Logging the access line failed:', logFailure);
        }
        // Emitting never throws; building the payload is guarded like the line above.
        try {
          announceCompleted(req, res, started);
        } catch (announceFailure) {
          console.error('Announcing the request failed:', announceFailure);
        }
      };
      if (store !== undefined) runWithRequestContext(store, log);
      else log();
    });
    next();
  };
}
