import { Router, type Request, type RequestHandler } from 'express';
import jwt from 'jsonwebtoken';
import { servesNoRoute } from '../../../libs/http/serving-router';
import { withCause } from '../../../libs/errors/base.error';
import {
  NotFoundError,
  ServiceUnavailableError,
} from '../../../libs/errors/http.errors';
import { stripTokenDisplayPrefix } from '../../oauth_provider/constants/constants';
import {
  agentHarnessSwitchedOn,
  orgHarnessLabsFlag,
  orgHarnessOn,
  type AgentHarnessEnvironment,
} from '../config';

/** The harness's own route namespace: every path under it is a harness route. */
export const AGENT_HARNESS_API_PREFIX = '/api/v1/agent-harness';

export const AGENT_HARNESS_NOT_ENABLED =
  'The agent harness is not enabled on this install.';

export const AGENT_HARNESS_NOT_ON_FOR_ORG =
  'The agent harness is not turned on for this organization.';

export const AGENT_HARNESS_SWITCH_UNREADABLE =
  'Whether the agent harness is on for this organization could not be checked. Try again in a moment.';

export const AGENT_HARNESS_NO_SUCH_ROUTE = 'No such agent harness route.';

type OrgHarness = (
  orgId: string,
  env: AgentHarnessEnvironment,
) => Promise<boolean | null>;

const skip: RequestHandler = (_req, _res, next) => {
  next();
};

/**
 * The org a request's bearer token names, read without verifying it. It only chooses which router answers: the
 * harness's routes and the classic ones each authenticate the request themselves, so a token that names another
 * org is refused by whichever router it reaches.
 */
export function claimedOrgId(req: Request): string | null {
  const header = req.headers.authorization;
  if (typeof header !== 'string') return null;
  const [scheme, token] = header.split(' ');
  if (scheme !== 'Bearer' || !token) return null;
  const claims = jwt.decode(stripTokenDisplayPrefix(token));
  if (claims === null || typeof claims !== 'object') return null;
  const orgId = (claims as Record<string, unknown>)['orgId'];
  return typeof orgId === 'string' && orgId !== '' ? orgId : null;
}

/**
 * Mounts a harness route family where the agent harness is on for the request's org (ADR-OPS-08). Elsewhere, and on
 * an install with the switch off (ADR-OPS-06), its requests fall through to the routes a release without the harness
 * has (a family nested in a classic prefix, such as `/api/v1/conversations/:id/runs`, reaches the classic router). A
 * request that names no org reaches the family, whose own authentication answers it.
 */
export const whenHarnessSwitchedOn = (
  router: RequestHandler,
  env: AgentHarnessEnvironment = process.env,
  harnessOn: OrgHarness = orgHarnessOn,
): RequestHandler => {
  if (!agentHarnessSwitchedOn(env)) return skip;
  const gated = Router();
  // `next('router')` leaves this router, so the request reaches what is mounted after it, as with the switch off.
  gated.use((req, _res, next) => {
    const orgId = claimedOrgId(req);
    if (orgId === null) {
      next();
      return;
    }
    harnessOn(orgId, env).then((on) => {
      next(on ? undefined : 'router');
    }, next);
  });
  gated.use(router);
  return gated;
};

/**
 * Every path in the harness's own namespace answers a JSON 404 that says why where the harness is off, before the
 * web app's SPA fallback could answer a GET with the page's HTML: an API client reads one plain answer, not a page.
 * Off on the install, every request; on, a request whose org has the harness off. An org switch that cannot be read
 * is a 503, never "not turned on".
 */
export const harnessNamespaceWhileOff = (
  env: AgentHarnessEnvironment = process.env,
  harnessOn: OrgHarness = orgHarnessLabsFlag,
): RequestHandler => {
  if (!agentHarnessSwitchedOn(env)) {
    return servesNoRoute<RequestHandler>(function harnessNamespaceWhileOff(
      _req,
      _res,
      next,
    ) {
      next(new NotFoundError(AGENT_HARNESS_NOT_ENABLED));
    }, 'refuses every harness path with 404 while the agent harness is off');
  }
  return servesNoRoute<RequestHandler>(function harnessNamespaceWhileOff(
    req,
    _res,
    next,
  ) {
    const orgId = claimedOrgId(req);
    if (orgId === null) {
      next();
      return;
    }
    harnessOn(orgId, env).then(
      (on) => {
        next(on ? undefined : new NotFoundError(AGENT_HARNESS_NOT_ON_FOR_ORG));
      },
      (error: unknown) => {
        next(
          withCause(
            new ServiceUnavailableError(AGENT_HARNESS_SWITCH_UNREADABLE, {
              retryAfter: '5',
            }),
            error,
          ),
        );
      },
    );
  }, 'refuses a harness path with 404 for an org where the harness is off, otherwise passes on');
};

/**
 * Mounted after every harness family: a path in the harness's namespace that none of them serves answers a JSON 404,
 * where the web app's SPA fallback would answer a GET with the page's HTML and a 200, so a removed route such as
 * `GET /model-accounts/me` reads as gone to an API client.
 */
export const harnessNamespaceUnmatched: RequestHandler =
  servesNoRoute<RequestHandler>((_req, _res, next) => {
    next(new NotFoundError(AGENT_HARNESS_NO_SUCH_ROUTE));
  }, 'answers 404 for a harness path no harness route matched');
