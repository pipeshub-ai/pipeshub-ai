import type { Request, RequestHandler } from 'express';

/**
 * A token with the `connector:ingest` scope is refused on every route. A route
 * that serves one puts this marker ahead of `authenticate`; while `enabled`
 * answers false the route counts as unmarked.
 */
export type IngestAllowance = () => Promise<boolean>;

const ALLOWANCE = Symbol('ingestAllowance');
const ROUTE_MARK = Symbol('ingestRoute');

type Marked = Request & { [ALLOWANCE]?: IngestAllowance };

export function acceptsIngestToken(
  enabled: (req: Request) => Promise<boolean>,
): RequestHandler {
  const mark: RequestHandler = (req, _res, next) => {
    // Asked only if the token turns out to carry the scope.
    (req as Marked)[ALLOWANCE] = () => enabled(req);
    next();
  };
  return Object.assign(mark, { [ROUTE_MARK]: true });
}

/** The allowance the request's route was marked with, if it was. */
export const ingestAllowanceOf = (req: Request): IngestAllowance | undefined =>
  (req as Marked)[ALLOWANCE];

export const isIngestMarker = (handler: unknown): boolean =>
  typeof handler === 'function' &&
  (handler as { [ROUTE_MARK]?: boolean })[ROUTE_MARK] === true;
