import { NextFunction, Request, Response, Router } from 'express';
import { Container } from 'inversify';
import { AuthMiddleware } from '../../../libs/middlewares/auth.middleware';
import { ExpectedRefusalError } from '../../../libs/errors/http.errors';
import { HTTP_STATUS } from '../../../libs/enums/http-status.enum';
import { BuildInfo, getBuildInfo } from '../../../libs/utils/build-info.utils';
import { userAdminCheck } from '../../user_management/middlewares/userAdminCheck';
import { requireScopes } from '../../../libs/middlewares/require-scopes.middleware';
import { OAuthScopeNames } from '../../../libs/enums/oauth-scopes.enum';
import { BUILD_EDITION, buildInfoOffered } from '../../../edition';

export interface BuildInfoView extends BuildInfo {
  edition: typeof BUILD_EDITION;
}

export interface BuildInfoRouterDeps {
  offered: () => boolean;
  edition: typeof BUILD_EDITION;
  build: () => BuildInfo;
}

const DEFAULT_DEPS: BuildInfoRouterDeps = {
  offered: buildInfoOffered,
  edition: BUILD_EDITION,
  build: getBuildInfo,
};

/**
 * The 404 where the build info is not offered. The settings pages ask on every visit and show nothing on
 * a 404, so it is logged at info. It keeps the name of a plain 404, which the log line carries as `error_type`.
 */
class BuildInfoNotOfferedError extends ExpectedRefusalError {
  constructor() {
    super('NOT_FOUND', 'Not found', HTTP_STATUS.NOT_FOUND);
    this.name = 'NotFoundError';
  }
}

/**
 * `GET /api/v1/build-info`: the version and commit this image was built from (`APP_VERSION` and `GIT_COMMIT`), for an
 * org admin; an OAuth token or PAT also needs `config:read`, as `GET /health` asks before it shows the same build.
 * Where the edition does not offer it, it answers 404, as a route that is not there.
 */
export function createBuildInfoRouter(
  container: Container,
  deps: BuildInfoRouterDeps = DEFAULT_DEPS,
): Router {
  const router = Router();
  const authMiddleware = container.get<AuthMiddleware>('AuthMiddleware');
  router.get(
    '/',
    authMiddleware.authenticate.bind(authMiddleware),
    requireScopes(OAuthScopeNames.CONFIG_READ),
    userAdminCheck,
    (_req: Request, res: Response, next: NextFunction) => {
      // Before the check: the 404 of an edition that does not offer it is not cached either.
      res.setHeader('Cache-Control', 'no-store');
      if (!deps.offered()) {
        next(new BuildInfoNotOfferedError());
        return;
      }
      const build = deps.build();
      const view: BuildInfoView = {
        edition: deps.edition,
        version: build.version,
        commitId: build.commitId,
      };
      res.status(200).json(view);
    },
  );
  return router;
}
