import type { Request, RequestHandler, Response, Router } from 'express';

/**
 * What a build without usage data collection answers for the Data Collection
 * setting, whatever was stored: nothing is collected.
 */
export const DATA_COLLECTION_OFF: Readonly<Record<string, unknown>> =
  Object.freeze({ enableMetricCollection: 'false' });

/**
 * Adds `GET /metricsCollection` to the configuration router. A build that
 * collects usage data serves this path, and the routes that change the
 * setting, from its own router, which the application mounts in front of this
 * one; this answer is reached only when that part is not in the build. The
 * routes that change the setting are not added: the application's 404 answers
 * them.
 */
export function addDataCollectionDefaultRoute(
  router: Router,
  guards: readonly RequestHandler[],
  answer: Readonly<Record<string, unknown>> = DATA_COLLECTION_OFF,
): void {
  router.get(
    '/metricsCollection',
    ...guards,
    (_req: Request, res: Response) => {
      res.status(200).json(answer).end();
    },
  );
}
