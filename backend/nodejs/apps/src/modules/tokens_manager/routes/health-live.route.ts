import type { Request, Response } from 'express';

export const HEALTH_LIVE_PATH = '/api/v1/health/live';

/**
 * Process liveness: the event loop turned and the HTTP server answered.
 *
 * It reads no store, calls no service and awaits nothing, so a slow database,
 * a hung connector or a saturated rate limiter cannot make it fail. That is the
 * point: a liveness probe that waits on dependencies restarts a healthy pod
 * for somebody else's outage. Dependency state is what `/api/v1/health` (the
 * deep check) is for. Keep this handler synchronous and free of imports from
 * the containers; `tests/health/health-live.test.ts` checks both.
 */
export function livenessHandler(_req: Request, res: Response): void {
  res.set('Cache-Control', 'no-store');
  res.status(200).json({ status: 'alive' });
}
