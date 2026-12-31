import type {
  ErrorRequestHandler,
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
 * Marks a middleware `use`d at a path that serves no route of its own: it
 * refuses, or does its work and passes the request on. The route inventory
 * build accepts it; any other path-mounted function that is not a router fails
 * that build. `why` says which it does.
 */
export function servesNoRoute<T extends RequestHandler | ErrorRequestHandler>(
  handler: T,
  why: string,
): T & { servesNoRoute: string } {
  return Object.assign(handler, { servesNoRoute: why });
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
