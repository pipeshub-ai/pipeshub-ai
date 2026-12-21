import type {
  NextFunction,
  Request,
  RequestHandler,
  Response,
  Router,
} from 'express';

/**
 * Marks a middleware that hands requests to a router of its own (a switch, a
 * router built on first use, one filled at start) with that router, so the
 * route inventory (scripts/route-inventory) can list its routes. Express keeps
 * no other link from the middleware to the routes it serves.
 */
export function servingRouter<T extends RequestHandler>(
  handler: T,
  router: Router,
): T & { routes: Router } {
  return Object.assign(handler, { routes: router });
}

/**
 * A middleware that builds its router on the first request (so mounting needs
 * nothing from a container yet) and serves it. `routes` builds it too, for the
 * route inventory; nothing reads it while serving.
 */
export function routerBuiltOnFirstUse(
  build: () => Router,
): RequestHandler & { routes: Router } {
  let router: Router | undefined;
  const handler = (req: Request, res: Response, next: NextFunction): void => {
    try {
      router ??= build();
      void router(req, res, next);
    } catch (error) {
      next(error);
    }
  };
  return Object.defineProperty(handler, 'routes', {
    get: () => (router ??= build()),
  }) as RequestHandler & { routes: Router };
}
