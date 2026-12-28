import { NextFunction, Request, Response } from 'express';
import { ConflictError } from '../../../libs/errors/http.errors';
import { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import type { ICacheService } from '../../../libs/services/cache/cacheService.interface';
import { withTimeout } from '../../../libs/services/cache/fail-fast-cache';
import { Logger } from '../../../libs/services/logger.service';
import { turnCallerOf } from './follow-up-turn';

const logger = Logger.getInstance({ service: 'Run claim' });

const NAMESPACE = 'chat:run-claim';
// Longer than the longest answer (DETACHED_RUN_MAX_MS), so an id is never free again while its run is going.
const CLAIM_TTL_SECONDS = 60 * 60;
// A hung cache must not hold the turn for long.
const CLAIM_TIMEOUT_MS = 1_000;

// The cache every replica shares (Redis, or PostgreSQL's cache table).
let sharedClaims: ICacheService | undefined;

/** Set once at boot; without a store no `runId` is refused. */
export const useRunClaims = (store: ICacheService | undefined): void => {
  sharedClaims = store;
};

/**
 * Takes the caller's `runId` in one step, before the turn is stored; the same id sent again is refused with 409. A
 * request that is itself refused gives the id back, so it can be corrected and sent again. A cache that cannot answer
 * refuses nothing.
 */
const claimRunId = async (req: Request, res: Response): Promise<void> => {
  const store = sharedClaims;
  const { runId } = (req.body ?? {}) as { runId?: unknown };
  if (!store || typeof runId !== 'string') return;
  const { orgId, userId } = turnCallerOf(req as AuthenticatedUserRequest);
  const key = `${String(orgId)}:${String(userId)}:${runId.toLowerCase()}`;
  const failed = (error: unknown): void => {
    logger.warn('Run id claim failed', {
      run_id: runId,
      error: error instanceof Error ? error.message : 'Unknown error',
    });
  };
  let claimed = true;
  try {
    claimed = await withTimeout(
      store.setIfAbsent(key, 1, {
        namespace: NAMESPACE,
        ttl: CLAIM_TTL_SECONDS,
      }),
      CLAIM_TIMEOUT_MS,
    );
  } catch (error) {
    failed(error);
  }
  if (!claimed) {
    throw new ConflictError(
      'This message was already sent. To send it again, use a new runId.',
    );
  }
  res.once('finish', () => {
    if (res.statusCode >= 400) {
      store.delete(key, { namespace: NAMESPACE }).catch(failed);
    }
  });
};

/** A turn's handler that starts one run for one `runId`. It takes the handler's place, so a turn the durable path took never gets here. */
export const oncePerRunId =
  <Req extends Request>(
    handler: (req: Req, res: Response, next: NextFunction) => Promise<void>,
  ): ((req: Req, res: Response, next: NextFunction) => Promise<void>) =>
  async (req, res, next) => {
    try {
      await claimRunId(req, res);
    } catch (error) {
      next(error);
      return;
    }
    await handler(req, res, next);
  };
