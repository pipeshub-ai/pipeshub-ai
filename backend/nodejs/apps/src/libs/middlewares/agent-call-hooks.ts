import type { Response } from 'express';
import { Logger } from '../services/logger.service';
import type { AuthenticatedUserRequest } from './types';

const logger = Logger.getInstance({ service: 'AgentCallHooks' });

/**
 * Sees each request that a bearer token (a personal access token, an OAuth app token or a service token) has just
 * authenticated, before the route runs. It may watch the response (`res.on('finish')`), but must not change the request,
 * delay it or answer it: it sits on the path of every token call.
 */
export type AgentCallRecorder = (
  req: AuthenticatedUserRequest,
  res: Response,
) => void;

const recordNothing: AgentCallRecorder = () => undefined;

let recorder: AgentCallRecorder = recordNothing;

/** Installs the recorder `recordAgentCall` hands requests to; none (the default) records nothing. */
export function setAgentCallRecorder(next?: AgentCallRecorder): void {
  recorder = next ?? recordNothing;
}

/**
 * Called by `AuthMiddleware.authenticate` right after it accepts a token. With no recorder installed it does nothing:
 * no listener, no read, no write. A recorder that throws is logged and the request goes on.
 */
export function recordAgentCall(
  req: AuthenticatedUserRequest,
  res: Response,
): void {
  try {
    recorder(req, res);
  } catch (err) {
    logger.warn('The agent call recorder failed', {
      error: err instanceof Error ? err.message : 'Unknown error',
    });
  }
}

const scopeDenied = new WeakSet();

/** Flags a request refused for lack of a scope, so a recorder can tell it from other refusals. */
export function markScopeDenied(req: object): void {
  scopeDenied.add(req);
}

export function wasScopeDenied(req: object): boolean {
  return scopeDenied.has(req);
}
