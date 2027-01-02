/**
 * The admin routes of a custom source, passed on to the connectors service with
 * the caller's own token. For a person signed in; who is an admin of which
 * source, the connectors service decides.
 */
import { NextFunction, RequestHandler, Response, Router } from 'express';
import { z } from 'zod';
import { currentOrgContext } from '../../libs/context/orgContext';
import { unansweredCallError } from '../../libs/errors/backend-error';
import {
  ForbiddenError,
  NotFoundError,
  ServiceUnavailableError,
} from '../../libs/errors/http.errors';
import { AuthenticatedUserRequest } from '../../libs/middlewares/types';
import { ValidationMiddleware } from '../../libs/middlewares/validation.middleware';
import { abortOnClientClose } from '../../libs/utils/release-on-close';
import { enterBody } from './body';
import { passes, refuseWhereNotOffered } from './feature';
import { INGEST_LIMITS } from './limits';
import { PLACE_WAIT_MS, Places, PlacesBusy, READING_CAPS } from './places';
import { relay } from './relay';

const CONNECTOR_ID = /^[A-Za-z0-9_-]{1,128}$/;
const TIMEOUT_MS = 30_000;
/**
 * In each route's own path, and the router is mounted with none: the shared
 * guards tell an API request by the whole path, which a mount would shorten.
 */
const PREFIX = '/api/v1/connectors';

export const ADMIN_ROUTES = [
  ['get', '/settings'],
  ['put', '/settings'],
  ['get', '/problems'],
  ['get', '/held-emails'],
  ['post', '/readers'],
  ['post', '/explain'],
  ['post', '/reopen'],
  ['post', '/held-emails/confirm'],
  ['get', '/full-sync'],
  ['post', '/full-sync/:holdId/decision'],
  ['post', '/credentials/:clientId/revoke-and-close'],
] as const;

export interface AdminDeps {
  /** The app's rate limiter and the like: these routes answer ahead of the body parsers, where those are not yet run. */
  guards?: RequestHandler[];
  enabled: () => Promise<boolean>;
  authenticate: RequestHandler;
  connectorUrl: () => string;
  /** The same limiter as the connector's permission explain route: one count per admin. */
  explainLimiter: RequestHandler;
}

const sourceParams = z.object({
  params: z.object({
    connectorId: z.string().regex(CONNECTOR_ID),
    clientId: z.string().optional(),
    holdId: z.string().optional(),
  }),
});

const CHANGES = new Set([
  'put /settings',
  'post /reopen',
  'post /held-emails/confirm',
  'post /full-sync/:holdId/decision',
]);

export function createAdminRouter(deps: AdminDeps): Router {
  const router = Router();
  const places = new Places(READING_CAPS, PLACE_WAIT_MS);

  const noSuchRoute = (): NotFoundError =>
    new NotFoundError('No such route.', { reasonCode: 'not_found' });

  const shaped: RequestHandler = (req, res, next) => {
    res.setHeader('Cache-Control', 'no-store');
    next(
      CONNECTOR_ID.test(req.params.connectorId ?? '')
        ? undefined
        : noSuchRoute(),
    );
  };

  // With the feature off, what exists can still be read and revoked, but not changed. The flag is the caller's
  // workspace's, so it is asked once the caller is known.
  const whenOn: RequestHandler = (_req, _res, next) => {
    void passes(deps.enabled).then(
      (on) => next(on ? undefined : noSuchRoute()),
      next,
    );
  };

  const signedIn: RequestHandler = (
    req: AuthenticatedUserRequest,
    _res,
    next,
  ) => {
    if (req.user && req.user.isOAuth !== true) {
      next();
      return;
    }
    next(
      new ForbiddenError('Sign in to manage this source.', {
        reasonCode: 'wrong_credential',
      }),
    );
  };

  /** The body is not parsed here: the connectors service parses it once, off its loop. */
  const passOn = async (
    req: AuthenticatedUserRequest,
    res: Response,
  ): Promise<void> => {
    // What follows the prefix and the query, each part encoded as it came.
    const path = req.url.slice(PREFIX.length).replace(/\/(?=$|\?)/, '');
    const clientGone = abortOnClientClose(res);
    let body: Buffer | undefined;
    let release: (() => void) | undefined;
    try {
      if (req.method !== 'GET') {
        ({ body, release } = await enterBody(req, {
          reading: places,
          orgId: String(currentOrgContext().orgId),
          client: String(req.user?.userId),
          kind: 'normal',
          limitBytes: INGEST_LIMITS.urgentRequestBytes,
          timeoutMs: INGEST_LIMITS.urgentBodySeconds * 1000,
          signal: clientGone,
        }));
      }
      await relay(req, res, {
        method: req.method,
        url: `${deps.connectorUrl()}${PREFIX}${path}`,
        body,
        clientGone,
        timeoutMs: TIMEOUT_MS,
      });
    } catch (error) {
      if (error instanceof PlacesBusy) {
        throw new ServiceUnavailableError(
          'The server is busy. Send this again shortly.',
          {
            reasonCode: 'server_busy',
            retryAfter: String(error.retryAfterSeconds),
          },
        );
      }
      // Nobody is left to answer.
      if (!clientGone.aborted) throw unansweredCallError(error) ?? error;
    } finally {
      release?.();
    }
  };

  const limitExplain: RequestHandler = (req, res, next) => {
    void deps.explainLimiter(req, res, next);
  };

  for (const [method, sub] of ADMIN_ROUTES) {
    router[method](
      `${PREFIX}/:connectorId/ingest-admin${sub}`,
      ...(deps.guards ?? []),
      shaped,
      (req, res, next) => deps.authenticate(req, res, next),
      signedIn,
      ...(CHANGES.has(`${method} ${sub}`)
        ? [whenOn, refuseWhereNotOffered]
        : []),
      ...(sub === '/explain' ? [limitExplain] : []),
      ValidationMiddleware.validate(sourceParams),
      (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
        passOn(req, res).catch(next);
      },
    );
  }
  return router;
}
