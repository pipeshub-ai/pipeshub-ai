import { Router, Response, NextFunction } from 'express';
import { reportsLostSignInLock } from '../utils/signInChanges';
import { Container } from 'inversify';
import { AuthMiddleware } from '../../../libs/middlewares/auth.middleware';
import { requireSessionAuth } from '../../../libs/middlewares/require-session-auth.middleware';
import { userAdminCheck } from '../../user_management/middlewares/userAdminCheck';
import { ValidationMiddleware } from '../../../libs/middlewares/validation.middleware';
import { z } from 'zod';
import { AuthMethodType } from '../types/auth-method';
import { AuthSessionRequest } from '../middlewares/types';
import { attachContainerMiddleware } from '../middlewares/attachContainer.middleware';
import { UserAccountController } from '../controller/userAccount.controller';
import {
  REMOVED_SIGN_IN_METHODS,
  RENAMED_SIGN_IN_METHODS,
  UNSUPPORTED_SIGN_IN_METHODS,
} from '../../../edition';
import { findSignInRemovalNotice } from '../services/signInRemoval.service';
import { getSignInGate } from '../../../libs/edition/sign-in-gate';
import { currentOrgContext } from '../../../libs/context/orgContext';
import { getOrgAuthConfigRepository } from '../../../libs/repositories/org-auth-config';
import { withHeldMethodsKept } from '../utils/removedSignInMethods';
import { judgingFailsClosed } from '../utils/signInMethodsThatWork';
import {
  BadRequestError,
  ForbiddenError,
} from '../../../libs/errors/http.errors';
const authMethodSchema = z.object({
  type: z.enum(AuthMethodType),
});
const authStepSchema = z.object({
  order: z.number(),
  allowedMethods: z
    .array(authMethodSchema)
    .nonempty('At least one method is required')
    .superRefine((methods, ctx) => {
      const methodSet = new Set();
      for (const method of methods) {
        if (methodSet.has(method.type)) {
          ctx.addIssue({
            code: 'custom',
            message: `Duplicate authentication method "${method.type}" in the same step`,
          });
        }
        methodSet.add(method.type);
      }
    }),
});

export const signInMethodRemoved = (type: string): string =>
  `"${type}" sign-in was removed in PipesHub 1.0. Use password, email OTP, Google or Microsoft sign-in instead.`;
export const signInMethodRenamed = (type: string, now: string): string =>
  `"${type}" sign-in is now "${now}". Use "${now}" instead.`;
export const signInMethodUnsupported = (type: string): string =>
  `"${type}" sign-in isn't supported. Use password, email OTP, Google or Microsoft sign-in instead.`;
export const signInMethodUnavailable = (type: string): string =>
  `"${type}" sign-in is not available: the license here does not cover it, or this installation has more users than its license covers. Choose another method, or check the License page.`;
export const SAML_KEPT_IN_ONE_STEP =
  'This workspace has SAML single sign-on saved, which is held back: the license here does not cover it, or this installation has more users than its license covers. While it is held back, the sign-in policy can be changed only when it is one step, before and after the change, so SAML stays exactly where it was. Save a one-step policy, or check the License page first.';
export const SAML_IN_MULTI_STEP_POLICY =
  "SAML single sign-on can't be combined with other sign-in steps yet. Use SAML on its own as a one-step sign-in, or remove it from the policy.";

// Custom validation for authSteps
const authStepsSchema = z
  .array(authStepSchema)
  .min(1, 'At least one authentication step is required')
  .max(3, 'A maximum of 3 authentication steps is allowed')
  .superRefine((steps, ctx) => {
    const orderSet = new Set();
    const globalMethodSet = new Set();

    for (const step of steps) {
      // Ensure unique step order
      if (orderSet.has(step.order)) {
        ctx.addIssue({
          code: 'custom',
          message: `Duplicate order found: ${step.order}`,
        });
      }
      orderSet.add(step.order);

      // Ensure unique authentication methods across all steps
      for (const method of step.allowedMethods) {
        if (REMOVED_SIGN_IN_METHODS.includes(method.type)) {
          ctx.addIssue({
            code: 'custom',
            message: signInMethodRemoved(method.type),
          });
        }
        if (UNSUPPORTED_SIGN_IN_METHODS.includes(method.type)) {
          ctx.addIssue({
            code: 'custom',
            message: signInMethodUnsupported(method.type),
          });
        }
        const renamed = RENAMED_SIGN_IN_METHODS[method.type];
        if (renamed) {
          ctx.addIssue({
            code: 'custom',
            message: signInMethodRenamed(method.type, renamed),
          });
        }
        if (globalMethodSet.has(method.type)) {
          ctx.addIssue({
            code: 'custom',
            message: `Authentication method "${method.type}" is repeated across multiple steps`,
          });
        }
        globalMethodSet.add(method.type);
      }
    }

    // The SAML callback completes sign-in on its own and cannot hand off to a
    // further step, so SAML inside a multi-step policy would skip the others.
    if (steps.length > 1 && globalMethodSet.has(AuthMethodType.SAML_SSO)) {
      ctx.addIssue({
        code: 'custom',
        message: SAML_IN_MULTI_STEP_POLICY,
      });
    }
  });
const authMethodValidationBody = z.object({
  authMethod: authStepsSchema,
});
const authMethodValidationSchema = z.object({
  body: authMethodValidationBody,
  query: z.object({}),
  params: z.object({}),
  headers: z.object({}),
});

export function createOrgAuthConfigRouter(container: Container) {
  const router = Router();
  router.use(reportsLostSignInLock);
  router.use(attachContainerMiddleware(container));
  // These settings decide how everyone signs in, so only an admin's interactive session may read or change them.
  const authMiddleware = container.get<AuthMiddleware>('AuthMiddleware');
  router.use(
    authMiddleware.authenticate.bind(authMiddleware),
    requireSessionAuth,
    userAdminCheck,
  );
  const userAccountController = container.get<UserAccountController>(
    'UserAccountController',
  );
  router.get(
    '/authMethods',
    async (req: AuthSessionRequest, res: Response, next: NextFunction) => {
      try {
        await userAccountController.getAuthMethod(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );
  router.get(
    '/signInRemoval',
    async (req: AuthSessionRequest, res: Response, next: NextFunction) => {
      try {
        res
          .status(200)
          .json(await findSignInRemovalNotice(String(req.user?.orgId)));
      } catch (error) {
        next(error);
      }
    },
  );
  router.post(
    '/',
    async (req: AuthSessionRequest, res: Response, next: NextFunction) => {
      try {
        await userAccountController.setUpAuthConfig(req, res);
      } catch (error) {
        next(error);
      }
    },
  );
  router.post(
    '/updateAuthMethod',
    ValidationMiddleware.validate(authMethodValidationSchema),
    async (req: AuthSessionRequest, res: Response, next: NextFunction) => {
      try {
        const unavailable = await judgingFailsClosed(() =>
          getSignInGate().unavailable({ strict: true }),
        );
        const steps = (req.body as z.infer<typeof authMethodValidationBody>)
          .authMethod;
        const held = steps
          .flatMap((step) => step.allowedMethods)
          .find((method) => unavailable.includes(method.type));
        if (held) throw new ForbiddenError(signInMethodUnavailable(held.type));
        if (unavailable.length > 0) {
          // The admin never saw the held-back methods, so a save keeps what is stored of them.
          const stored = await getOrgAuthConfigRepository().get(
            String(currentOrgContext().orgId),
          );
          const kept = withHeldMethodsKept(
            steps,
            stored?.authSteps,
            unavailable,
          );
          if (kept === null) throw new BadRequestError(SAML_KEPT_IN_ONE_STEP);
          (req.body as { authMethod: unknown }).authMethod = kept;
        }
        const orgId = String(currentOrgContext().orgId);
        await userAccountController.updateAuthMethod(req, res, next, () =>
          // What the admin sent, without the held-back methods: nobody can sign in with those now.
          judgingFailsClosed(() =>
            userAccountController.assertEveryStepUsable(steps, orgId),
          ),
        );
      } catch (error) {
        next(error);
      }
    },
  );

  return router;
}
