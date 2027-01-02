import {
  Router,
  type NextFunction,
  type Request,
  type Response,
} from 'express';
import type { Container } from 'inversify';
import { OAuthScopeNames } from '../../../libs/enums/oauth-scopes.enum';
import { servesNoRoute } from '../../../libs/http/serving-router';
import { addSharingRoutes } from '../../../ee/modules/dashboard-sharing/routes/sharing.routes';
import { AuthMiddleware } from '../../../libs/middlewares/auth.middleware';
import { requireAppSession } from '../../../libs/middlewares/require-app-session.middleware';
import { requireScopes } from '../../../libs/middlewares/require-scopes.middleware';
import { ValidationMiddleware } from '../../../libs/middlewares/validation.middleware';
import type { AppConfig } from '../../tokens_manager/config/config';
import { createDashboardsController } from '../controller/dashboards.controller';
import { requirePerson } from '../middlewares/require-person.middleware';
import { quietValidation } from '../refusals';
import { TileService } from '../services/tile-service';
import {
  copyDashboardSchema,
  createDashboardSchema,
  listDashboardsSchema,
  openDashboardSchema,
  previewSchema,
  restoreDashboardSchema,
  resultsSchema,
  saveDashboardSchema,
  takeOutUnseenSchema,
} from '../validators/dashboards.validators';

export const DASHBOARDS_API_PREFIX = '/api/v1/dashboards';

/** Answers, refusals too, are one person's at one moment: no browser and no proxy keeps them. */
const noStore = servesNoRoute(function noStore(
  _req: Request,
  res: Response,
  next: NextFunction,
): void {
  res.setHeader('Cache-Control', 'no-store');
  next();
}, 'sets Cache-Control: no-store and passes on');

/**
 * Saved dashboards. Whether they are served at all is decided where this router is mounted (`whenDashboardsAreOn`), so
 * whoever lists the routes always sees every one. A program may read; only a person in the app writes.
 */
export function createDashboardsRouter(container: Container): Router {
  const router = Router();
  const authMiddleware = container.get<AuthMiddleware>('AuthMiddleware');
  const authenticate = authMiddleware.authenticate.bind(authMiddleware);
  const dashboards = createDashboardsController(
    new TileService(container.get<AppConfig>('AppConfig')),
  );
  const readDashboards = requireScopes(OAuthScopeNames.DASHBOARD_READ);
  const readRecords = requireScopes(OAuthScopeNames.KB_READ);

  router.use(noStore);

  router.get(
    '/capabilities',
    authenticate,
    requirePerson,
    readDashboards,
    readRecords,
    dashboards.capabilities,
  );
  router.get(
    '/',
    authenticate,
    requirePerson,
    readDashboards,
    ValidationMiddleware.validate(listDashboardsSchema),
    dashboards.list,
  );
  router.post(
    '/',
    authenticate,
    requireAppSession,
    requirePerson,
    ValidationMiddleware.validate(createDashboardSchema),
    dashboards.create,
  );
  // Reads, though they are posted: the question is too long for an address.
  router.post(
    '/preview',
    authenticate,
    requirePerson,
    readDashboards,
    readRecords,
    ValidationMiddleware.validate(previewSchema),
    dashboards.preview,
  );
  router.post(
    '/:dashboardId/results',
    authenticate,
    requirePerson,
    readDashboards,
    readRecords,
    ValidationMiddleware.validate(resultsSchema),
    dashboards.results,
  );
  router.get(
    '/:dashboardId/versions',
    authenticate,
    requirePerson,
    readDashboards,
    dashboards.versions,
  );
  router.post(
    '/:dashboardId/restore',
    authenticate,
    requireAppSession,
    requirePerson,
    ValidationMiddleware.validate(restoreDashboardSchema),
    dashboards.restore,
  );
  router.get(
    '/:dashboardId',
    authenticate,
    requirePerson,
    readDashboards,
    ValidationMiddleware.validate(openDashboardSchema),
    dashboards.open,
  );
  router.put(
    '/:dashboardId',
    authenticate,
    requireAppSession,
    requirePerson,
    ValidationMiddleware.validate(saveDashboardSchema),
    dashboards.save,
  );
  router.delete(
    '/:dashboardId',
    authenticate,
    requireAppSession,
    requirePerson,
    dashboards.remove,
  );

  router.post(
    '/:dashboardId/copy',
    authenticate,
    requireAppSession,
    requirePerson,
    ValidationMiddleware.validate(copyDashboardSchema),
    dashboards.copy,
  );
  router.post(
    '/:dashboardId/take-out-unseen',
    authenticate,
    requireAppSession,
    requirePerson,
    ValidationMiddleware.validate(takeOutUnseenSchema),
    dashboards.takeOutUnseen,
  );

  addSharingRoutes(router, authenticate);

  router.use(quietValidation);

  return router;
}
