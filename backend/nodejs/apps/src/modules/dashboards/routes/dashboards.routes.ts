import {
  Router,
  type NextFunction,
  type Request,
  type Response,
} from 'express';
import type { Container } from 'inversify';
import { OAuthScopeNames } from '../../../libs/enums/oauth-scopes.enum';
import { servesNoRoute } from '../../../libs/http/serving-router';
import { AuthMiddleware } from '../../../libs/middlewares/auth.middleware';
import { requireAppSession } from '../../../libs/middlewares/require-app-session.middleware';
import { requireScopes } from '../../../libs/middlewares/require-scopes.middleware';
import { ValidationMiddleware } from '../../../libs/middlewares/validation.middleware';
import type { AppConfig } from '../../tokens_manager/config/config';
import { userAdminCheck } from '../../user_management/middlewares/userAdminCheck';
import { createDashboardsController } from '../controller/dashboards.controller';
import { requirePerson } from '../middlewares/require-person.middleware';
import { quietValidation } from '../refusals';
import { ReportService } from '../services/report-service';
import { TileService } from '../services/tile-service';
import {
  adminUnshareSchema,
  copyDashboardSchema,
  createDashboardSchema,
  listDashboardsSchema,
  listSharedSchema,
  openDashboardSchema,
  peopleSchema,
  previewSchema,
  restoreDashboardSchema,
  resultsSchema,
  saveDashboardSchema,
  snapshotSchema,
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
  const config = container.get<AppConfig>('AppConfig');
  const dashboards = createDashboardsController(
    new TileService(config),
    new ReportService(config),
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
  router.post(
    '/:dashboardId/snapshots',
    authenticate,
    requireAppSession,
    requirePerson,
    ValidationMiddleware.validate(snapshotSchema),
    dashboards.snapshot,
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

  for (const [act, run] of [
    ['share', dashboards.share],
    ['unshare', dashboards.unshare],
  ] as const)
    router.post(
      `/:dashboardId/${act}`,
      authenticate,
      requireAppSession,
      requirePerson,
      ValidationMiddleware.validate(peopleSchema),
      run,
    );
  // An administrator can stop a share without seeing what is shared. The role is read from the store at each request.
  router.get(
    '/admin/shared',
    authenticate,
    requireAppSession,
    requirePerson,
    userAdminCheck,
    ValidationMiddleware.validate(listSharedSchema),
    dashboards.listShared,
  );
  router.post(
    '/:dashboardId/admin-unshare',
    authenticate,
    requireAppSession,
    requirePerson,
    userAdminCheck,
    ValidationMiddleware.validate(adminUnshareSchema),
    dashboards.adminUnshare,
  );

  router.use(quietValidation);

  return router;
}
