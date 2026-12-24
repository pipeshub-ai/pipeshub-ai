import { Router, Request, Response, NextFunction } from 'express';
import { z } from 'zod';
import { Container } from 'inversify';
import { ValidationMiddleware } from '../../../libs/middlewares/validation.middleware';
import { AuthMiddleware } from '../../../libs/middlewares/auth.middleware';

import { userAdminCheck } from '../middlewares/userAdminCheck';
import {
  AuthenticatedServiceRequest,
  AuthenticatedUserRequest,
} from '../../../libs/middlewares/types';
import { OrgController } from '../controller/org.controller';
import { passwordValidator } from '../../auth/utils/passwordValidator';
import { attachContainerMiddleware } from '../../auth/middlewares/attachContainer.middleware';
import { FileProcessorFactory } from '../../../libs/middlewares/file_processor/fp.factory';
import { FileProcessingType } from '../../../libs/middlewares/file_processor/fp.constant';
import { requireScopes } from '../../../libs/middlewares/require-scopes.middleware';
import { requireSessionAuth } from '../../../libs/middlewares/require-session-auth.middleware';
import { OAuthScopeNames } from '../../../libs/enums/oauth-scopes.enum';
import { emailCheck } from '../../../libs/utils/zod-formats';
import { TokenScopes } from '../../../libs/enums/token-scopes.enum';
import { getOrgRepository } from '../../../libs/repositories/org';
import { NotFoundError } from '../../../libs/errors/http.errors';
import { createKeyedRateLimiter } from '../../../libs/middlewares/rate-limit.middleware';
import { Logger } from '../../../libs/services/logger.service';

export const ORG_CREATION_ATTEMPTS_PER_MINUTE = 10;

export const OrgCreationBody = z
  .object({
    accountType: z.enum(['individual', 'business']),
    shortName: z.string().optional(),
    contactEmail: z.string().check(emailCheck('Invalid email format')),
    registeredName: z.string().optional(), // Will be enforced conditionally
    // A missing or malformed value is refused by the token check (403), never echoed by a validation error.
    setupToken: z.string().optional().catch(undefined),
    adminFullName: z.string().min(1, 'Admin full name required'),
    password: z
      .string()
      .min(8, 'Minimum 8 characters password required')
      .refine(passwordValidator, {
        message:
          'Password should have minimum 8 characters with at least one uppercase, one lowercase, one number and one special character, and be no longer than 72 bytes',
      }),
    sendEmail: z.boolean().optional(),
    // Where the signup came from; a malformed value is dropped, never a 400.
    ref: z.string().optional().catch(undefined),
    referrerDomain: z.string().optional().catch(undefined),
    // The admin ticked "Don't email me" in the sign-up notice; a malformed value is dropped, never a 400.
    contactOptOut: z.boolean().optional().catch(undefined),
    permanentAddress: z
      .object({
        addressLine1: z.string().optional(),
        city: z.string().optional(),
        state: z.string().optional(),
        country: z.string().optional(),
        postCode: z.string().optional(),
      })
      .optional(),
  })
  .refine(
    (data) => {
      // If accountType is 'business', registeredName must be present
      return data.accountType === 'business' ? !!data.registeredName : true;
    },
    {
      message: 'Registered Name is required for business accounts',
      path: ['registeredName'], // This ensures the error is associated with registeredName
    },
  );

const OnboardingStatusUpdateBody = z.object({
  status: z.enum(['configured', 'notConfigured', 'skipped']),
});

const OnboardingStatusUpdateValidationSchema = z.object({
  body: OnboardingStatusUpdateBody,
  query: z.object({}),
  params: z.object({}),
  headers: z.object({}),
});

const OrgCreationValidationSchema = z.object({
  body: OrgCreationBody,
  query: z.object({}),
  params: z.object({}),
  headers: z.object({}),
});

const UpdatePermanentAddressBody = z.object({
  addressLine1: z.string().optional(),
  city: z.string().optional(),
  state: z.string().optional(),
  country: z.string().optional(),
  postCode: z.string().optional(),
});

// fields are optional to allow partial updates
const UpdateBody = z
  .object({
    contactEmail: z.string().check(emailCheck('Invalid email format')).optional(),
    registeredName: z.string().optional(),
    shortName: z.string().optional(),
    permanentAddress: UpdatePermanentAddressBody.optional(),
  })

const UpdateValidationSchema = z.object({
  body: UpdateBody,
  query: z.object({}),
  params: z.object({}),
  headers: z.object({}),
});

export function createOrgRouter(container: Container) {
  const router = Router();
  const authMiddleware = container.get<AuthMiddleware>('AuthMiddleware');

  router.use(attachContainerMiddleware(container));

  // Anyone may call org creation on a new install, so guesses at the setup token are limited per address.
  const orgCreationRateLimiter = createKeyedRateLimiter(
    Logger.getInstance({ service: 'OrgRouter' }),
    {
      prefix: 'org-create',
      maxRequestsPerMinute: ORG_CREATION_ATTEMPTS_PER_MINUTE,
      message:
        'Too many attempts to create the organisation. Please try again later.',
      shared: true,
    },
  );

  router.get(
    '/exists',
    async (_req: Request, res: Response, next: NextFunction) => {
      try {
        const orgController = container.get<OrgController>('OrgController');
        await orgController.checkOrgExistence(res);
      } catch (error) {
        next(error);
      }
    },
  );

  router.post(
    '/',
    ValidationMiddleware.validate(OrgCreationValidationSchema),
    orgCreationRateLimiter,
    async (req: Request, res: Response, next: NextFunction) => {
      try {
        const orgController = container.get<OrgController>('OrgController');
        await orgController.createOrg(req, res);
      } catch (error) {
        next(error);
      }
    },
  );

  router.get(
    '/',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.ORG_READ),
    async (req: Request, res: Response, next: NextFunction) => {
      try {
        const orgController = container.get<OrgController>('OrgController');
        await orgController.getOrganizationById(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.put(
    '/',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.ORG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(UpdateValidationSchema),
    async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const orgController = container.get<OrgController>('OrgController');
        await orgController.updateOrganizationDetails(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.delete(
    '/',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.ORG_ADMIN),
    userAdminCheck,
    async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const orgController = container.get<OrgController>('OrgController');
        await orgController.deleteOrganization(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.put(
    '/logo',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.ORG_WRITE),
    // Before the upload, so a non-admin's body is never read.
    userAdminCheck,
    ...FileProcessorFactory.createBufferUploadProcessor({
      fieldName: 'file',
      allowedMimeTypes: [
        'image/png',
        'image/jpeg',
        'image/jpg',
        'image/webp',
        'image/gif',
        'image/svg+xml',
      ],
      maxFilesAllowed: 1,
      isMultipleFilesAllowed: false,
      processingType: FileProcessingType.BUFFER,
      maxFileSize: 2 * 1024 * 1024,
      strictFileUpload: true,
    }).getMiddleware,
    async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const orgController = container.get<OrgController>('OrgController');
        await orgController.updateOrgLogo(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );
  router.delete(
    '/logo',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.ORG_WRITE),
    userAdminCheck,
    async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const orgController = container.get<OrgController>('OrgController');
        await orgController.removeOrgLogo(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );
  router.get(
    '/logo',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.ORG_READ),
    async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const orgController = container.get<OrgController>('OrgController');
        await orgController.getOrgLogo(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.get(
    '/onboarding-status',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.ORG_READ),
    async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const orgController = container.get<OrgController>('OrgController');
        await orgController.getOnboardingStatus(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.put(
    '/onboarding-status',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.ORG_WRITE),
    userAdminCheck,
    ValidationMiddleware.validate(OnboardingStatusUpdateValidationSchema),
    async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const orgController = container.get<OrgController>('OrgController');
        await orgController.updateOnboardingStatus(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  /**
   * GET /org/internal
   * Internal service-to-service read of the organisation a USER_LOOKUP scoped
   * token names (the connectors service writes a brand-new org's graph node
   * from it). The org id comes only from the token.
   */
  router.get(
    '/internal',
    authMiddleware.scopedTokenValidator(TokenScopes.USER_LOOKUP),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const orgId = req.tokenPayload?.orgId as string | undefined;
        const org =
          orgId === undefined || orgId === ''
            ? null
            : await getOrgRepository().getLive(orgId);
        if (!org) {
          throw new NotFoundError('Organization not found');
        }
        res.json({
          _id: org._id,
          accountType: org.accountType,
          registeredName: org.registeredName,
        });
      } catch (error) {
        next(error);
      }
    },
  );

  // Health check endpoint
  router.get('/health', (_req: Request, res: Response) => {
    res.json({
      status: 'healthy',
      timestamp: new Date().toISOString(),
    });
  });

  return router;
}
