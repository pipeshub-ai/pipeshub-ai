/**
 * The door of the custom source push API. It is mounted ahead of the shared
 * body parsers and answers every request on its paths itself. It only checks
 * who is calling and holds the limits of one call; which source the credential
 * belongs to, and whether the body is right, the connectors service decides.
 */
import {
  NextFunction,
  Request,
  RequestHandler,
  Response,
  Router,
} from 'express';
import { currentOrgContext } from '../../libs/context/orgContext';
import { BaseError } from '../../libs/errors/base.error';
import { unansweredCallError } from '../../libs/errors/backend-error';
import {
  ForbiddenError,
  NotFoundError,
  ServiceUnavailableError,
} from '../../libs/errors/http.errors';
import type { AuthMiddleware } from '../../libs/middlewares/auth.middleware';
import { ErrorMiddleware } from '../../libs/middlewares/error.middleware';
import { acceptsIngestToken } from '../../libs/middlewares/ingest-token';
import { isSafePathSegment } from '../../libs/middlewares/safe-path-params.middleware';
import { AuthenticatedUserRequest } from '../../libs/middlewares/types';
import { CONNECTOR_INGEST_SCOPE } from '../../libs/utils/ingest-scope';
import { abortOnClientClose } from '../../libs/utils/release-on-close';
import { INGEST_APP_CLIENT_ID_PREFIX } from '../oauth_provider/constants/constants';
import { enterBody } from './body';
import {
  isCustomSourcesEnabled,
  passes,
  refuseWhereNotOffered,
} from './feature';
import { INGEST_LIMITS } from './limits';
import {
  PLACE_WAIT_MS,
  PlaceKind,
  Places,
  PlacesBusy,
  READING_CAPS,
  STATE_READ_CAPS,
  WORKING_CAPS,
} from './places';
import { relay } from './relay';

export const INGEST_PATH = '/api/v1/connectors/:connectorId/ingest';

/** Every path of the door. It captures nothing, so a malformed escape is counted before a later route fails to decode it. */
export const INGEST_ANY = /^\/api\/v1\/connectors\/[^/]+\/ingest(?:\/.*)?$/i;
const CONNECTOR_ID = /^[A-Za-z0-9_-]{1,128}$/;
/** A client still sending after its answer is cut off after this. */
const UNREAD_BODY_GRACE_MS = 10_000;

/** How a route is limited. `read` needs no working place; `urgent` takes access away. */
type RouteClass = PlaceKind | 'read';

export const INGEST_ROUTES: ReadonlyArray<
  readonly ['get' | 'post' | 'put', string, RouteClass]
> = [
  ['get', '', 'read'],
  ['post', '/groups', 'normal'],
  ['post', '/containers', 'normal'],
  ['post', '/items', 'normal'],
  ['post', '/items/access', 'urgent'],
  ['post', '/access/changes', 'urgent'],
  ['post', '/delete', 'urgent'],
  ['post', '/sessions', 'normal'],
  ['get', '/sessions/:sessionId', 'read'],
  ['post', '/sessions/:sessionId/complete', 'normal'],
  ['post', '/sessions/:sessionId/abort', 'normal'],
  ['post', '/uploads', 'upload'],
  ['post', '/uploads/complete', 'upload'],
  ['post', '/uploads/abort', 'normal'],
  ['post', '/status', 'read'],
  ['get', '/problems', 'read'],
  ['put', '/schema', 'normal'],
  ['get', '/schema', 'read'],
];

/** Routes whose body holds ids or a schema, not entries: the size of an urgent one, the time of any other. */
const SMALL_BODIES = new Set([
  '/status',
  '/schema',
  '/uploads/complete',
  '/uploads/abort',
  '/sessions',
  '/sessions/:sessionId/complete',
  '/sessions/:sessionId/abort',
]);

/**
 * Who may push: a push client acting as itself, holding the push scope and no
 * other. Never a person, a personal token or another application. Which source
 * it is bound to, the connectors service decides before it answers anything.
 */
const requirePushCredential: RequestHandler = (
  req: AuthenticatedUserRequest,
  _res,
  next,
) => {
  const user = req.user;
  const scopes: unknown = user?.oauthScopes;
  if (
    user?.isOAuth === true &&
    user.principalKind === 'app' &&
    // Places are counted by it: a caller without one would share an empty key.
    typeof user.oauthClientId === 'string' &&
    user.oauthClientId.startsWith(INGEST_APP_CLIENT_ID_PREFIX) &&
    Array.isArray(scopes) &&
    scopes.length === 1 &&
    scopes[0] === CONNECTOR_INGEST_SCOPE
  ) {
    next();
    return;
  }
  next(
    new ForbiddenError('Use the push credential of this source.', {
      reasonCode: 'wrong_credential',
    }),
  );
};

export const pushCaller = (
  authMiddleware: () => AuthMiddleware,
): RequestHandler[] => [
  // Without the mark a token with the push scope is refused by `authenticate`. Where custom sources are not offered it
  // passes, to be told so.
  acceptsIngestToken(() => passes(isCustomSourcesEnabled)),
  (req, res, next) => authMiddleware().authenticate(req, res, next),
  requirePushCredential,
  refuseWhereNotOffered,
];

export interface IngestTimings {
  placeWaitMs: number;
  bodyMs: number;
  urgentBodyMs: number;
  gatewayMs: number;
  unreadBodyGraceMs: number;
}

export interface IngestDoorOptions {
  /** The app's rate limiter, plug-in middleware and query-name guard: the same instances other routes run. */
  guards: RequestHandler[];
  caller: RequestHandler[];
  connectorUrl: () => string;
  timings?: Partial<IngestTimings>;
}

const DEFAULT_TIMINGS: IngestTimings = {
  placeWaitMs: PLACE_WAIT_MS,
  bodyMs: INGEST_LIMITS.bodySeconds * 1000,
  urgentBodyMs: INGEST_LIMITS.urgentBodySeconds * 1000,
  gatewayMs: INGEST_LIMITS.gatewaySeconds * 1000,
  unreadBodyGraceMs: UNREAD_BODY_GRACE_MS,
};

/** Every answer is private, and a body nobody will read does not keep its connection for long. */
const prepare =
  (graceMs: number): RequestHandler =>
  (req, res, next) => {
    res.setHeader('Cache-Control', 'no-store');
    res.once('finish', () => {
      if (req.complete) return;
      req.removeAllListeners('data');
      req.resume();
      const timer = setTimeout(() => {
        if (!req.complete) req.socket.destroy();
      }, graceMs);
      timer.unref();
      req.once('close', () => {
        clearTimeout(timer);
      });
    });
    next();
  };

const REASON_BY_STATUS: Record<number, string> = {
  400: 'invalid_request',
  401: 'not_authenticated',
  403: 'wrong_credential',
};

/** Errors of the shared middleware get this API's `reasonCode`; the app's own handler then answers them. */
const answerError = (
  thrown: Error,
  req: Request,
  res: Response,
  next: NextFunction,
): void => {
  // A service that gave no answer is mapped here, to say below that the call may be sent again.
  const error = unansweredCallError(thrown) ?? thrown;
  if (error instanceof BaseError) {
    const reasonCode = REASON_BY_STATUS[error.statusCode];
    if (reasonCode !== undefined && error.metadata?.reasonCode === undefined) {
      Object.assign(error, { metadata: { ...error.metadata, reasonCode } });
    }
    if (error.statusCode === 401) res.setHeader('WWW-Authenticate', 'Bearer');
    if (error.statusCode === 503) {
      Object.assign(error, {
        metadata: {
          reasonCode: 'server_busy',
          retryAfter: '1',
          ...error.metadata,
        },
      });
    }
  }
  ErrorMiddleware.handleError()(error, req, res, next);
};

export function createIngestDoor(options: IngestDoorOptions): Router {
  const timings = { ...DEFAULT_TIMINGS, ...options.timings };
  const reading = new Places(READING_CAPS, timings.placeWaitMs);
  const working = new Places(WORKING_CAPS, timings.placeWaitMs);
  const stateReads = new Places(STATE_READ_CAPS, timings.placeWaitMs);

  const push =
    (method: 'get' | 'post' | 'put', sub: string, routeClass: RouteClass) =>
    async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ): Promise<void> => {
      const connectorId = req.params.connectorId ?? '';
      const clientGone = abortOnClientClose(res);
      try {
        // Inside the `try`: with no org bound it throws, and the call is answered.
        const orgId = String(currentOrgContext().orgId);
        // Places are counted by the credential. The source id in the path is the
        // caller's to make up, and a new one each time would always go first.
        const client = String(req.user?.oauthClientId);
        if (!CONNECTOR_ID.test(connectorId)) {
          throw new NotFoundError('No such source.', {
            reasonCode: 'not_found',
          });
        }
        // `.` and `..` survive encoding and would name another route of the service.
        const sessionId = req.params.sessionId;
        if (sessionId !== undefined && !isSafePathSegment(sessionId)) {
          throw new NotFoundError('No such full sync.', {
            reasonCode: 'not_found',
          });
        }
        const kind: PlaceKind = routeClass === 'read' ? 'normal' : routeClass;
        const pool = routeClass === 'read' ? stateReads : working;
        // A state read's body is at most a hundred ids, and it holds no working place.
        const limitBytes =
          routeClass === 'urgent' || SMALL_BODIES.has(sub)
            ? INGEST_LIMITS.urgentRequestBytes
            : INGEST_LIMITS.requestBytes;

        let body: Buffer | undefined;
        let release: () => void;
        if (method === 'get') {
          release = await pool.take(orgId, client, kind, clientGone);
        } else {
          ({ body, release } = await enterBody(req, {
            reading,
            working: pool,
            orgId,
            client,
            kind,
            limitBytes,
            timeoutMs:
              routeClass === 'urgent' ? timings.urgentBodyMs : timings.bodyMs,
            signal: clientGone,
            bodyOptional: sub === '/sessions/:sessionId/abort',
          }));
        }

        try {
          const query = req.originalUrl.indexOf('?');
          await relay(req, res, {
            method: method.toUpperCase(),
            url:
              `${options.connectorUrl()}/api/v1/connectors/${connectorId}/ingest${sub.replace(
                ':sessionId',
                encodeURIComponent(sessionId ?? '').replace(/%3A/g, ':'),
              )}` + (query < 0 ? '' : req.originalUrl.slice(query)),
            body,
            clientGone,
            timeoutMs: timings.gatewayMs,
          });
        } finally {
          release();
        }
      } catch (error) {
        // Nobody is left to answer.
        if (clientGone.aborted) return;
        if (error instanceof PlacesBusy) {
          next(
            new ServiceUnavailableError(
              'The server is busy. Send this again shortly.',
              {
                reasonCode: 'server_busy',
                retryAfter: String(error.retryAfterSeconds),
              },
            ),
          );
          return;
        }
        next(error);
      }
    };

  const router = Router();
  // Ahead of every route, so that whatever is asked under these paths is counted.
  router.all(INGEST_ANY, prepare(timings.unreadBodyGraceMs), ...options.guards);
  for (const [method, sub, routeClass] of INGEST_ROUTES) {
    router[method](
      `${INGEST_PATH}${sub}`,
      ...options.caller,
      push(method, sub, routeClass),
    );
  }
  // Anything else under the path is answered here too, so the shared parsers never read it.
  const unknown: RequestHandler = (req, _res, next) => {
    next(
      /\/ingest\/sessions(\/|$)/.test(req.path)
        ? new NotFoundError('This install does not offer a full sync.', {
            reasonCode: 'not_offered',
          })
        : new NotFoundError('No such route.', { reasonCode: 'not_found' }),
    );
  };
  for (const path of [INGEST_PATH, `${INGEST_PATH}/*`]) {
    router.all(path, ...options.caller, unknown);
  }
  router.use(answerError);
  return router;
}
