import { NextFunction, Request, Response, Router } from 'express';
import type { Container } from 'inversify';
import { servesNoRoute } from '../../../libs/http/serving-router';
import { OAuthScopeNames } from '../../../libs/enums/oauth-scopes.enum';
import { TokenScopes } from '../../../libs/enums/token-scopes.enum';
import { AuthMiddleware } from '../../../libs/middlewares/auth.middleware';
import { requireScopes } from '../../../libs/middlewares/require-scopes.middleware';
import { requireSessionAuth } from '../../../libs/middlewares/require-session-auth.middleware';
import { ValidationMiddleware } from '../../../libs/middlewares/validation.middleware';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import { auditedConfigStore } from '../../../modules/configuration_manager/utils/config-audit';
import { userAdminCheck } from '../../../modules/user_management/middlewares/userAdminCheck';
import {
  replaceDataCollectionApiDocs,
  resetDataCollectionApiDocs,
} from './api-docs';
import {
  getMetricsCollection,
  setMetricsCollectionPushInterval,
  setMetricsCollectionRemoteServer,
  toggleMetricsCollection,
} from './controller';
import {
  metricsCollectionPushIntervalSchema,
  metricsCollectionRemoteServerSchema,
  metricsCollectionToggleSchema,
} from './validators';

/**
 * Where the Data Collection routes are mounted: beside the configuration
 * manager's own routes, which the application mounts after the plug-ins'. A
 * build without this plug-in keeps only the configuration manager's read,
 * which answers that nothing is collected, and the application's 404 answers
 * the rest.
 */
export const DATA_COLLECTION_MOUNT_PATH = '/api/v1/configurationManager';

/** Builds the Data Collection routes from the configuration manager's container. */
export type DataCollectionRouterFactory = (container: Container) => Router;

/**
 * Settings answers can carry stored values, so no browser or proxy cache may
 * keep a copy. Only these paths: the router sits in front of every other
 * configuration route.
 */
const noStore = servesNoRoute(function noStore(
  _req: Request,
  res: Response,
  next: NextFunction,
): void {
  res.setHeader('Cache-Control', 'no-store');
  next();
}, 'sets Cache-Control: no-store and passes on');

/** The Data Collection routes: the setting, its push interval and its collector address. */
export function createDataCollectionRouter(container: Container): Router {
  const router = Router();
  router.use('/metricsCollection', noStore);
  router.use('/internal/metricsCollection', noStore);
  // Not audited: reads and the /internal/ route, where a service saves what it owns.
  const serviceStore = container.get<KeyValueStoreService>(
    'KeyValueStoreService',
  );
  // An admin route that saves a setting must be given this store: each saved setting is one audit line.
  const adminStore = auditedConfigStore(serviceStore);
  const authMiddleware = container.get<AuthMiddleware>('AuthMiddleware');
  // The AuthMiddleware constructor binds authenticate to its instance; this type says so. It is handed over
  // as is, not bound again, so route checks recognise it.
  const bound: { readonly authenticate: AuthMiddleware['authenticate'] } =
    authMiddleware;
  const authenticate = bound.authenticate;

  router.put(
    '/metricsCollection/toggle',
    authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(metricsCollectionToggleSchema),
    toggleMetricsCollection(adminStore),
  );

  router.post(
    '/internal/metricsCollection/toggle',
    authMiddleware.scopedTokenValidator(TokenScopes.FETCH_CONFIG),
    ValidationMiddleware.validate(metricsCollectionToggleSchema),
    toggleMetricsCollection(serviceStore),
  );

  router.get(
    '/metricsCollection',
    authenticate,
    requireScopes(OAuthScopeNames.CONFIG_READ),
    userAdminCheck,
    getMetricsCollection(serviceStore),
  );

  router.patch(
    '/metricsCollection/pushInterval',
    authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(metricsCollectionPushIntervalSchema),
    setMetricsCollectionPushInterval(adminStore),
  );

  router.patch(
    '/metricsCollection/serverUrl',
    authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.CONFIG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(metricsCollectionRemoteServerSchema),
    setMetricsCollectionRemoteServer(adminStore),
  );

  return router;
}

let routerFactory: DataCollectionRouterFactory = createDataCollectionRouter;

/** What a plug-in that serves the Data Collection routes its own way brings besides its router. */
export interface DataCollectionSettingsOptions {
  /**
   * Its own API reference of these routes (an OpenAPI overlay file), merged in
   * place of this plug-in's.
   */
  apiReference?: string;
}

/**
 * Extension point: a plug-in built together with this one may serve the same
 * routes its own way (its own guards, store or checks), and document them. It
 * calls this from its `register`; every plug-in registers before any start
 * hook builds the routes and before the API reference is assembled, so the
 * order of the plug-in list does not matter.
 */
export function serveDataCollectionSettingsWith(
  factory: DataCollectionRouterFactory,
  options: DataCollectionSettingsOptions = {},
): void {
  routerFactory = factory;
  if (options.apiReference !== undefined)
    replaceDataCollectionApiDocs(options.apiReference);
}

/** The factory the start hook builds the routes with. */
export function dataCollectionRouterFactory(): DataCollectionRouterFactory {
  return routerFactory;
}

/** Back to the factory above and this plug-in's API reference. For tests. */
export function resetDataCollectionRouterFactory(): void {
  routerFactory = createDataCollectionRouter;
  resetDataCollectionApiDocs();
}
