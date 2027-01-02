// Copyright (c) 2026 PipesHub Inc.
// Licensed under the PipesHub Enterprise License. See the LICENSE file in this
// ee folder. Free for development, testing and evaluation. Production use needs
// a PipesHub licence key.

import type { RequestHandler, Router } from 'express';
import { requireAppSession } from '../../../../libs/middlewares/require-app-session.middleware';
import { ValidationMiddleware } from '../../../../libs/middlewares/validation.middleware';
import { requirePerson } from '../../../../modules/dashboards/middlewares/require-person.middleware';
import {
  adminUnshareSchema,
  listSharedSchema,
  peopleSchema,
} from '../../../../modules/dashboards/validators/dashboards.validators';
import { userAdminCheck } from '../../../../modules/user_management/middlewares/userAdminCheck';
import { createSharingController } from '../controller/sharing.controller';

/**
 * The routes of sharing, on the router of the dashboards: behind the same switch, with the same checks. They are there
 * whatever the licence says; only giving somebody a dashboard is refused without one.
 */
export function addSharingRoutes(
  router: Router,
  authenticate: RequestHandler,
): void {
  const sharing = createSharingController();

  for (const act of ['share', 'unshare'] as const)
    router.post(
      `/:dashboardId/${act}`,
      authenticate,
      requireAppSession,
      requirePerson,
      ValidationMiddleware.validate(peopleSchema),
      sharing[act],
    );
  // An administrator can stop a share without seeing what is shared. The role is read from the store at each request.
  router.get(
    '/admin/shared',
    authenticate,
    requireAppSession,
    requirePerson,
    userAdminCheck,
    ValidationMiddleware.validate(listSharedSchema),
    sharing.listShared,
  );
  router.post(
    '/:dashboardId/admin-unshare',
    authenticate,
    requireAppSession,
    requirePerson,
    userAdminCheck,
    ValidationMiddleware.validate(adminUnshareSchema),
    sharing.adminUnshare,
  );
}
