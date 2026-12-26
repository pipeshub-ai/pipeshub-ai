import { NextFunction, Request, Response } from 'express';
import { isNativeId } from '../../../libs/repositories/ids';
import { PAT_APP_CLIENT_ID_PREFIX } from '../../oauth_provider/constants/constants';
import { HarnessForbiddenError } from '../domain/errors';
import type { PrincipalKind } from '../domain/principal';
import { RunVia } from '../domain/run-spec';
import { transportError } from './errors';

export const identityString = (value: unknown): string | null => {
  if (typeof value === 'string' && value.length > 0) return value;
  if (isNativeId(value)) return String(value);
  return null;
};

/**
 * Whether the verified credential is an app or a personal access token
 * limited to some knowledge (main #4451). Python enforces that limit on every
 * request the token makes; a durable run does its work later without the
 * token, so it could not hold the run to the limit. Such a credential never
 * starts, opens or resumes one: a chat turn is answered by today's loop, and
 * the harness's own routes refuse it.
 */
export function knowledgeLimited(req: Request): boolean {
  const user = (req as Request & { user?: Record<string, unknown> }).user;
  // A personal access token's limit as stored now (null: none), or an OAuth
  // app token's signed limit; the auth middleware sets one or the other.
  return [user?.['knowledgeLimit'], user?.['oauthAppKnowledgeLimit']].some(
    (limit) => typeof limit === 'object' && limit !== null,
  );
}

export const KNOWLEDGE_LIMITED_MESSAGE =
  'This token is limited to some of your knowledge, and durable runs cannot hold to that limit yet. Use a token without a knowledge limit.';

/** For every route that opens or continues an existing run: refuses a token a start refuses, in the same words. */
export function requireUnlimitedKnowledge(
  req: Request,
  _res: Response,
  next: NextFunction,
): void {
  next(
    knowledgeLimited(req)
      ? transportError(new HarnessForbiddenError(KNOWLEDGE_LIMITED_MESSAGE))
      : undefined,
  );
}

/**
 * How the caller authenticated (x.pipeshub `via`, audited), read only from
 * what the auth middleware verified: a scoped service token (the Slack bot),
 * a service-account identity or an OAuth token with no person behind it (an
 * app's client_credentials token, a service account's own token) is
 * `service`; any other OAuth access token is `pat` or `oauth_app` by its
 * client; anything else a user session. The body is never consulted.
 */
export function requestVia(req: Request): RunVia {
  const verified = req as Request & {
    tokenPayload?: unknown;
    user?: Record<string, unknown>;
  };
  const user = verified.user;
  const kind = user?.['principalKind'];
  if (
    (verified.tokenPayload !== undefined && verified.tokenPayload !== null) ||
    user?.['isServiceAccount'] === true ||
    (kind !== undefined && kind !== 'human')
  ) {
    return 'service';
  }
  if (user?.['isOAuth'] !== true) return 'session';
  const clientId = user['oauthClientId'];
  return typeof clientId === 'string' &&
    clientId.startsWith(PAT_APP_CLIENT_ID_PREFIX)
    ? 'pat'
    : 'oauth_app';
}

export const UNIDENTIFIED_CALLER_MESSAGE =
  "This agent can't answer unidentified users. Sign in to PipesHub with your own account to use it. " +
  'Integrations should use a personal access token, which acts as its user.';

/**
 * Throws unless a person is behind the verified credential. A run does its
 * work later, without the request, so this is the one place that can tell: an
 * app's client_credentials token carries a person's id (its creator's) and a
 * service account's own token carries the account's, and neither is that
 * person asking (see `oauth_provider/utils/principal-kind.ts`). A session and
 * a linked Slack person carry no kind; any other kind is refused.
 */
export function refuseUnidentifiedCaller(req: Request): void {
  const user = (req as Request & { user?: Record<string, unknown> }).user;
  const kind = user?.['principalKind'];
  if (
    (kind !== undefined && kind !== 'human') ||
    user?.['isServiceAccount'] === true
  ) {
    throw new HarnessForbiddenError(UNIDENTIFIED_CALLER_MESSAGE);
  }
}

/** Route form of `refuseUnidentifiedCaller`, for every route that starts or continues a run. */
export function requireIdentifiedCaller(
  req: Request,
  _res: Response,
  next: NextFunction,
): void {
  try {
    refuseUnidentifiedCaller(req);
  } catch (error) {
    next(transportError(error));
    return;
  }
  next();
}

/**
 * Who a run acts as (OWD-2): the person the auth middleware verified, never
 * the body. Read by everything that admits a run, so it refuses a caller with
 * no person behind it even on a route without `requireIdentifiedCaller`.
 */
export function requestPrincipalKind(req: Request): PrincipalKind {
  refuseUnidentifiedCaller(req);
  return 'user';
}
