import {
  Router,
  Request,
  RequestHandler,
  Response,
  NextFunction,
} from 'express';
import { z } from 'zod';
import { Container } from 'inversify';
import { ValidationMiddleware } from '../../../libs/middlewares/validation.middleware';
import { AuthMiddleware } from '../../../libs/middlewares/auth.middleware';
import { userExists, userExistsOrRemoved } from '../middlewares/userExists';
import { userAdminCheck } from '../middlewares/userAdminCheck';
import { userAdminOrSelfCheck } from '../middlewares/userAdminOrSelfCheck';
// import { attachContainerMiddleware } from '../../auth/middlewares/attachContainer.middleware';
import { accountTypeCheck } from '../middlewares/accountTypeCheck';
import { Logger } from '../../../libs/services/logger.service';
import type { RedisService } from '../../../libs/services/redis.service';
import {
  addressRateLimitPerMinute,
  createEmailRateLimiter,
  lazyRedisCounter,
} from '../../../libs/middlewares/email-rate-limit.middleware';
import {
  createInviteMailLimiter,
  type InviteMail,
} from '../../../libs/middlewares/invite-mail-limit.middleware';
import { smtpConfigCheck } from '../middlewares/smtpConfigCheck';
import { requireEmbeddingModel } from '../../enterprise_search/utils/default-chat-model';
import { KeyValueStoreService } from '../../../libs/services/keyValueStore.service';
import {
  AuthenticatedServiceRequest,
  AuthenticatedUserRequest,
} from '../../../libs/middlewares/types';
import { UserController } from '../controller/users.controller';
import { TokenScopes } from '../../../libs/enums/token-scopes.enum';
import { FileProcessorFactory } from '../../../libs/middlewares/file_processor/fp.factory';
import { FileProcessingType } from '../../../libs/middlewares/file_processor/fp.constant';
import { AppConfig, loadAppConfig } from '../../tokens_manager/config/config';
import { getUserRepository } from '../../../libs/repositories/user';
import {
  BadRequestError,
  ForbiddenError,
  NotFoundError,
  UnauthorizedError,
} from '../../../libs/errors/http.errors';
import {
  ADMIN_ACCESS_REQUIRED_MESSAGE,
  OWN_ADMIN_CHECK_ONLY_MESSAGE,
  findOrgAdminUserIds,
  getActiveUserOrgStanding,
  isUserOrgAdmin,
} from '../services/user-admin.service';
import { MailService } from '../services/mail.service';
import { AuthService } from '../services/auth.service';
import { EntitiesEventProducer } from '../services/entity_events.service';
import { NotificationProducer } from '../../notification/service/notification.producer';
import { MailProducer } from '../../mail/services/mail.producer';
import {
  ORG_CONTROLLER_FACTORY,
  OrgControllerFactory,
  USER_CONTROLLER_FACTORY,
  UserControllerFactory,
} from '../container/controller-factories';
import { OrgController } from '../controller/org.controller';
import { requireScopes } from '../../../libs/middlewares/require-scopes.middleware';
import {
  isAdminRole,
  requireSessionAuth,
  requireSessionAuthForFields,
} from '../../../libs/middlewares/require-session-auth.middleware';
import { OAuthScopeNames } from '../../../libs/enums/oauth-scopes.enum';
import { emailCheck } from '../../../libs/utils/zod-formats';
import { addChatPanelRoutes } from './chat-panel.routes';
import { acceptsIngestToken } from '../../../libs/middlewares/ingest-token';
import { isCustomSourcesEnabled } from '../../custom_source/feature';
import {
  ADDRESS_BATCH,
  answerAddresses,
} from '../services/push-addresses.service';
import { confirmHold, listHolds } from '../services/push-holds.service';
import { SCREEN_LANGUAGES } from '../constants/constants';

const UserIdUrlParams = z.object({
  id: z.string().regex(/^[a-fA-F0-9]{24}$/, 'Invalid UserId'),
});

const UserIdValidationSchema = z.object({
  body: z.object({}),
  query: z.object({}),
  params: UserIdUrlParams,
  headers: z.object({}),
});
// `deleteData=true`: what only the person could reach is deleted at the purge instead of handed to an admin.
const DeleteUserValidationSchema = UserIdValidationSchema.extend({
  query: z.object({ deleteData: z.enum(['true', 'false']).optional() }),
});
const MultipleUserBody = z.object({
  userIds: z
    .array(
      z
        .string()
        .regex(
          /^[a-fA-F0-9]{24}$/,
          'Each user ID must be a 24-character user ID. Remove any empty or incomplete IDs and try again.',
        ),
    )
    .min(1, 'Send at least one user ID to look up.'),
});
const MultipleUserValidationSchema = z.object({
  body: MultipleUserBody,
  query: z.object({}),
  params: z.object({}),
  headers: z.object({}),
});

// No control characters: a store may drop one, and would then answer for another address.
const PushAddress = z
  .string()
  .min(3)
  .max(320)
  .regex(/^\P{Cc}*$/u);

const PushHoldConfirmValidationSchema = z.object({
  body: z.strictObject({
    address: PushAddress,
    seen: z.string().min(1).max(128),
    confirmedBy: z.string().min(1).max(128),
  }),
  query: z.object({}),
  params: z.object({}),
  headers: z.object({}),
});

const PushAddressesValidationSchema = z.object({
  body: z.strictObject({
    addresses: z.array(PushAddress).min(1).max(ADDRESS_BATCH),
  }),
  query: z.object({}),
  params: z.object({}),
  headers: z.object({}),
});

const createUserBody = z.object({
  fullName: z.string().min(1, 'Full name is required'),
  email: z.string().check(emailCheck('Invalid email')),
  mobile: z
    .string()
    .optional()
    .refine((val) => !val || /^\+?[0-9]{10,15}$/.test(val), {
      message: 'Invalid mobile number',
    }),
  designation: z.string().optional(),
  // Absent → member (resolveOptionalUserRole). Present must be admin|member.
  role: z.enum(['admin', 'member']).optional(),
  // Starting password for the bundled demo personas only (@acme-demo.example);
  // the controller refuses it for any other address and checks complexity.
  password: z.string().optional(),
});

// As long as a service account's name may be.
const PERSON_NAME_MAX = 100;
const personName = (field: string): z.ZodString =>
  z
    .string()
    .trim()
    .max(
      PERSON_NAME_MAX,
      `${field} can have at most ${String(PERSON_NAME_MAX)} characters`,
    );

const updateUserBody = z
  .object({
    fullName: personName('fullName')
      .min(1, 'fullName must have at least one character')
      .optional(),
    email: z.string().check(emailCheck('Invalid email')).optional(),
    mobile: z
      .string()
      .optional()
      .refine((val) => !val || /^\+?[0-9]{10,15}$/.test(val), {
        message: 'Invalid mobile number',
      }),
    designation: z.string().optional(),
    firstName: personName('firstName').optional(),
    lastName: personName('lastName').optional(),
    middleName: personName('middleName').optional(),
    address: z
      .object({
        addressLine1: z.string().optional(),
        city: z.string().optional(),
        state: z.string().optional(),
        postCode: z.string().optional(),
        country: z.string().optional(),
      })
      .optional(),
    dataCollectionConsent: z.boolean().optional(),
    hasLoggedIn: z.boolean().optional(),
    role: z.enum(['admin', 'member']).optional(),
  })
  .strict(); // Use strict mode to reject unknown fields

const createUserValidationSchema = z.object({
  body: createUserBody,
  query: z.object({}),
  params: z.object({}),
  headers: z.object({}),
});

const bulkInviteBody = z.object({
  emails: z
    .array(z.string())
    .min(1, 'emails are required')
    .max(1000, 'At most 1000 people can be invited at once'),
  groupIds: z
    .array(
      z
        .string()
        .regex(/^[a-fA-F0-9]{24}$/, 'groupIds must contain valid group IDs'),
    )
    .optional(),
  role: z.enum(['admin', 'member']).optional(),
});

const bulkInviteCheckValidationSchema = z.object({
  body: z.object({
    emails: z.array(z.string().max(320)).max(1000),
  }),
  query: z.object({}),
  params: z.object({}),
  headers: z.object({}),
});

const bulkInviteValidationSchema = z.object({
  body: bulkInviteBody,
  query: z.object({}),
  params: z.object({}),
  headers: z.object({}),
});

const updateFullNameBody = z.object({
  fullName: personName('fullName').min(
    1,
    'fullName must have at least one character',
  ),
});

const updateFirstNameBody = z.object({
  firstName: personName('firstName').min(1, 'firstName is required'),
});

const updateLastNameBody = z.object({
  lastName: personName('lastName').min(1, 'lastName is required'),
});

const updateEmailBody = z.object({
  email: z.string().check(emailCheck('Valid email is required')),
});

const updateUserFullNameValidationSchema = z.object({
  body: updateFullNameBody,
  query: z.object({}),
  params: UserIdUrlParams,
  headers: z.object({}),
});
const updateUserFirstNameValidationSchema = z.object({
  body: updateFirstNameBody,
  query: z.object({}),
  params: UserIdUrlParams,
  headers: z.object({}),
});
const updateUserLastNameValidationSchema = z.object({
  body: updateLastNameBody,
  query: z.object({}),
  params: UserIdUrlParams,
  headers: z.object({}),
});

const updateDesignationBody = z.object({
  designation: z.string().min(1, 'designation is required'),
});

const updateUserDesignationValidationSchema = z.object({
  body: updateDesignationBody,
  query: z.object({}),
  params: UserIdUrlParams,
  headers: z.object({}),
});

const updateUserLanguageValidationSchema = z.object({
  body: z.object({ language: z.enum(SCREEN_LANGUAGES) }).strict(),
  query: z.object({}),
  params: UserIdUrlParams,
  headers: z.object({}),
});

const updateUserPersonalInstructionsValidationSchema = z.object({
  // An empty text removes them.
  body: z
    .object({ personalInstructions: z.string().trim().max(1000) })
    .strict(),
  query: z.object({}),
  params: UserIdUrlParams,
  headers: z.object({}),
});

const updateUserEmailValidationSchema = z.object({
  body: updateEmailBody,
  query: z.object({}),
  params: UserIdUrlParams,
  headers: z.object({}),
});

const updateUserValidationSchema = z.object({
  body: updateUserBody,
  query: z.object({}),
  params: UserIdUrlParams,
  headers: z.object({}),
});
const emailIdValidationSchema = z.object({
  body: updateEmailBody,
  query: z.object({}),
  params: z.object({}),
  headers: z.object({}),
});

const epochMsParam = z
  .string()
  .optional()
  // Signed: a day before 1970, which the date picker allows, is a negative epoch.
  .refine((val) => val === undefined || /^-?\d{1,15}$/.test(val), {
    message: 'date filters must be epoch milliseconds',
  });

const getAllUsersQueryParams = z.object({
  page: z
    .string()
    .optional()
    .refine((val) => val === undefined || /^[1-9]\d*$/.test(val), {
      message: 'page must be a positive integer',
    }),
  limit: z
    .string()
    .optional()
    .refine(
      (val) =>
        val === undefined ||
        (/^[1-9]\d*$/.test(val) && parseInt(val, 10) <= 100),
      {
        message: 'limit must be a positive integer no greater than 100',
      },
    ),
  search: z.string().optional(),
  hasLoggedIn: z.enum(['true', 'false']).optional(),
  isBlocked: z.enum(['true', 'false']).optional(),
  isDisabled: z.enum(['true', 'false']).optional(),
  // Date filters, as epoch milliseconds: `From` inclusive, `To` exclusive.
  joinedFrom: epochMsParam,
  joinedTo: epochMsParam,
  lastActiveFrom: epochMsParam,
  lastActiveTo: epochMsParam,
  // Opt-in, for the screens that pick who belongs to a group or a team.
  // Service accounts are left out of this list by default on purpose — see the
  // filter in `getAllUsers` — so a caller that wants them has to say so.
  includeServiceAccounts: z.enum(['true', 'false']).optional(),
  groupIds: z
    .string()
    .optional()
    .refine(
      (val) =>
        val === undefined ||
        val
          .split(',')
          .filter(Boolean)
          .every((id) => /^[a-fA-F0-9]{24}$/.test(id)),
      {
        message:
          'groupIds must be a comma-separated list of valid MongoDB ObjectIds',
      },
    ),
});

const getAllUsersValidationSchema = z.object({
  body: z.object({}),
  query: getAllUsersQueryParams,
  params: z.object({}),
  headers: z.object({}),
});

const listUsersGraphQueryParams = z.object({
  page: z
    .string()
    .optional()
    .refine((val) => val === undefined || /^[1-9]\d*$/.test(val), {
      message: 'page must be a positive integer',
    }),
  limit: z
    .string()
    .optional()
    .refine(
      (val) =>
        val === undefined ||
        (/^[1-9]\d*$/.test(val) && parseInt(val, 10) <= 100),
      {
        message: 'limit must be a positive integer no greater than 100',
      },
    ),
  search: z.string().optional(),
  // The same opt-in as `GET /users`, and the connector service applies the same
  // rule: honoured for an administrator, ignored for anyone else.
  includeServiceAccounts: z.enum(['true', 'false']).optional(),
});

const listUsersGraphValidationSchema = z.object({
  body: z.object({}),
  query: listUsersGraphQueryParams,
  params: z.object({}),
  headers: z.object({}),
});

// `fetch/with-groups` had no schema at all, so its one parameter was accepted
// only because nothing looked. Declared here so it is part of the route.
const withGroupsValidationSchema = z.object({
  body: z.object({}),
  query: z.object({
    includeServiceAccounts: z.enum(['true', 'false']).optional(),
  }),
  params: z.object({}),
  headers: z.object({}),
});

export function createUserRouter(container: Container) {
  const router = Router();
  const authMiddleware = container.get<AuthMiddleware>('AuthMiddleware');
  // eslint-disable-next-line @typescript-eslint/unbound-method -- AuthMiddleware binds authenticate in its constructor, and the route tests match the injected function itself
  const { authenticate } = authMiddleware;
  const logger = container.get<Logger>('Logger');
  const config = container.get<AppConfig>('AppConfig');
  // The setup gate reads the install's own store, each read scoped to the caller's org there. The store is looked
  // up when a request comes in, so a router can be built without it.
  const embeddingGate: RequestHandler = function embeddingGate(req, res, next) {
    const store = container.isBound('KeyValueStoreService')
      ? container.get<KeyValueStoreService>('KeyValueStoreService')
      : undefined;
    void requireEmbeddingModel(store)(req, res, next);
  };
  // Todo: Apply Rate Limiter Middleware
  // Todo: Apply Validation Middleware
  // Routes

  // Both routes that change an address mail a link to it, so one address gets only so many. Counted apart from opening
  // the link (`email-change`), which a flood of requests must not block. After `userExists`: `req.user` is the person
  // being changed. Only a change by its owner sends mail, so nobody else's request uses up an address's allowance.
  const emailChangeRateLimiter = createEmailRateLimiter(
    lazyRedisCounter(() => container.get<RedisService>('RedisService')),
    logger,
    {
      prefix: 'email-change-request',
      maxPerMinute: addressRateLimitPerMinute(),
      emailOf: (req) => {
        const { user } = req as AuthenticatedUserRequest;
        const email = (req.body as { email?: string } | undefined)?.email;
        const isChange =
          email?.toLowerCase().trim() !==
          String(user?.email ?? '')
            .toLowerCase()
            .trim();
        return user?.userId === req.params.id && isChange ? email : undefined;
      },
    },
  );

  // Invitations go out through the organization's mail server, from any member to any address.
  const limitInvites = (
    mailOf: (req: Request) => InviteMail | Promise<InviteMail>,
  ): RequestHandler =>
    createInviteMailLimiter(
      lazyRedisCounter(() => container.get<RedisService>('RedisService')),
      logger,
      mailOf,
    );

  router.get(
    '/',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.USER_READ),
    ValidationMiddleware.validate(getAllUsersValidationSchema),
    async (req: Request, res: Response, next: NextFunction) => {
      try {
        const userController = container.get<UserController>('UserController');
        await userController.getAllUsers(req, res);
      } catch (error) {
        next(error);
      }
    },
  );

  router.get(
    '/fetch/with-groups',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.USER_READ),
    ValidationMiddleware.validate(withGroupsValidationSchema),
    async (req: Request, res: Response, next: NextFunction) => {
      try {
        const userController = container.get<UserController>('UserController');
        await userController.getAllUsersWithGroups(req, res);
      } catch (error) {
        next(error);
      }
    },
  );

  // The caller's own live role, and whether it is a person or a service account. No OAuth
  // scope: it discloses only the bearer's own.
  // Internal services use it to resolve OAuth/PAT roles and to learn that a session
  // has ended, a token was revoked or its user deleted (authenticate answers 401).
  router.get(
    '/me/role',
    // A Python service asks this about a push client on a push route; the
    // client's token alone does not open it.
    acceptsIngestToken(
      async (req) =>
        (await authMiddleware.hasServiceCredential(
          req,
          TokenScopes.CALLER_ROLE,
        )) && (await isCustomSourcesEnabled()),
    ),
    authMiddleware.authenticate,
    async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const standing = await getActiveUserOrgStanding(
          String(req.user?.userId ?? ''),
          String(req.user?.orgId ?? ''),
        );
        if (standing === null) {
          throw new UnauthorizedError('User not found, please login again');
        }
        const { role, kind } = standing;
        // A personal access token's limit as stored now, which the Python
        // services enforce in place of the one it was signed with.
        const knowledgeLimit: unknown = req.user?.knowledgeLimit;
        res
          .status(200)
          .json(
            knowledgeLimit === undefined
              ? { role, kind }
              : { role, kind, knowledgeLimit },
          );
      } catch (error) {
        next(error);
      }
    },
  );

  // The caller's own chat context-panel choices; before the `/:id` routes.
  addChatPanelRoutes(router, container);

  router.get(
    '/:id/email',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.USER_READ),
    ValidationMiddleware.validate(UserIdValidationSchema),
    userAdminCheck,
    userExists,
    async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const userController = container.get<UserController>('UserController');
        await userController.getUserEmailByUserId(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.put(
    '/:id/unblock',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.USER_WRITE),
    ValidationMiddleware.validate(UserIdValidationSchema),
    userAdminCheck,

    async (req: Request, res: Response, next: NextFunction) => {
      try {
        const userController = container.get<UserController>('UserController');
        await userController.unblockUser(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  // SEC-AZ-08: an admin switches a member off or back on; the org is the caller's, never the request's.
  router.put(
    '/:id/deactivate',
    authenticate,
    requireScopes(OAuthScopeNames.USER_WRITE),
    ValidationMiddleware.validate(UserIdValidationSchema),
    userAdminCheck,
    async (req: Request, res: Response, next: NextFunction) => {
      try {
        const userController = container.get<UserController>('UserController');
        await userController.deactivateUser(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  // SEC-AZ-08: an admin switches a member off or back on; the org is the caller's, never the request's.
  router.put(
    '/:id/reactivate',
    authenticate,
    requireScopes(OAuthScopeNames.USER_WRITE),
    ValidationMiddleware.validate(UserIdValidationSchema),
    userAdminCheck,
    async (req: Request, res: Response, next: NextFunction) => {
      try {
        const userController = container.get<UserController>('UserController');
        await userController.reactivateUser(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.post(
    '/by-ids',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.USER_READ),
    ValidationMiddleware.validate(MultipleUserValidationSchema),
    async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const userController = container.get<UserController>('UserController');
        await userController.getUsersByIds(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.get(
    '/email/exists',
    authMiddleware.scopedTokenValidator(TokenScopes.USER_LOOKUP),
    ValidationMiddleware.validate(emailIdValidationSchema),
    async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const userController = container.get<UserController>('UserController');
        await userController.checkUserExistsByEmail(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );
  /**
   * GET /users/internal/admin-users
   * Internal service-to-service endpoint.
   * Returns admin user IDs for the given organization.
   * orgId is accepted ONLY from the scoped token payload.
   * Protected by USER_LOOKUP scoped token (generated by Python services from scopedJwtSecret).
   */
  router.get(
    '/internal/admin-users',
    authMiddleware.scopedTokenValidator(TokenScopes.USER_LOOKUP),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const orgId = req.tokenPayload?.orgId;
        if (!orgId) {
          res.status(400).json({ error: 'Organization ID is required' });
          return;
        }

        const adminUserIds = await findOrgAdminUserIds(orgId);

        res.status(200).json({ adminUserIds });
        return;
      } catch (error) {
        next(error);
      }
    },
  );

  /**
   * POST /users/internal/push-addresses
   * Internal S2S: who has each address a custom source names, and whether the account is on hold. The org is the token's.
   */
  router.post(
    '/internal/push-addresses',
    authMiddleware.scopedTokenValidator(TokenScopes.PUSH_ADDRESS_READ),
    ValidationMiddleware.validate(PushAddressesValidationSchema),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const orgId: unknown = req.tokenPayload?.orgId;
        if (typeof orgId !== 'string' || orgId === '') {
          throw new BadRequestError('Organization ID is required');
        }
        const { addresses } = req.body as { addresses: string[] };
        res
          .status(200)
          .json({ answers: await answerAddresses(orgId, addresses) });
      } catch (error) {
        next(error);
      }
    },
  );

  /**
   * POST /users/internal/push-holds
   * Internal S2S: which of these addresses have an account on hold that an administrator can confirm.
   */
  router.post(
    '/internal/push-holds',
    authMiddleware.scopedTokenValidator(TokenScopes.PUSH_ADDRESS_READ),
    ValidationMiddleware.validate(PushAddressesValidationSchema),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const orgId: unknown = req.tokenPayload?.orgId;
        if (typeof orgId !== 'string' || orgId === '') {
          throw new BadRequestError('Organization ID is required');
        }
        const { addresses } = req.body as { addresses: string[] };
        res.status(200).json({ holds: await listHolds(orgId, addresses) });
      } catch (error) {
        next(error);
      }
    },
  );

  /**
   * POST /users/internal/push-holds/confirm
   * Internal S2S: an administrator confirmed whose an address is. The caller has checked that they are one.
   */
  router.post(
    '/internal/push-holds/confirm',
    authMiddleware.scopedTokenValidator(TokenScopes.PUSH_HOLD_CONFIRM),
    ValidationMiddleware.validate(PushHoldConfirmValidationSchema),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const orgId: unknown = req.tokenPayload?.orgId;
        if (typeof orgId !== 'string' || orgId === '') {
          throw new BadRequestError('Organization ID is required');
        }
        const body = req.body as {
          address: string;
          seen: string;
          confirmedBy: string;
        };
        const answer = await confirmHold(orgId, body.address, body.seen);
        logger.info('user.push_hold_confirmed', {
          orgId,
          accountId: answer.accountId,
          confirmedBy: body.confirmedBy,
          lifted: answer.lifted,
        });
        res.status(200).json(answer);
      } catch (error) {
        next(error);
      }
    },
  );

  /**
   * GET /users/internal/:id/adminCheck
   * Internal S2S admin check. Uses USER_LOOKUP scoped token (no user-session role).
   * Token userId must match :id; admin privilege is verified from User.role in DB.
   */
  router.get(
    '/internal/:id/adminCheck',
    authMiddleware.scopedTokenValidator(TokenScopes.USER_LOOKUP),
    ValidationMiddleware.validate(UserIdValidationSchema),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const tokenUserId = req.tokenPayload?.userId;
        const orgId = req.tokenPayload?.orgId;
        const pathUserId = req.params.id;

        if (!tokenUserId || !orgId) {
          throw new NotFoundError('Account not found');
        }
        if (String(tokenUserId) !== String(pathUserId)) {
          throw new ForbiddenError(OWN_ADMIN_CHECK_ONLY_MESSAGE);
        }

        const isAdmin = await isUserOrgAdmin(
          String(tokenUserId),
          String(orgId),
        );
        if (!isAdmin) {
          throw new ForbiddenError(ADMIN_ACCESS_REQUIRED_MESSAGE);
        }

        res.status(200).json({ message: 'User has admin access' });
        return;
      } catch (error) {
        next(error);
      }
    },
  );

  router.get(
    '/internal/:id',
    authMiddleware.scopedTokenValidator(TokenScopes.USER_LOOKUP),
    ValidationMiddleware.validate(UserIdValidationSchema),
    async (
      req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const userId = req.params.id;
        const orgId = req.tokenPayload?.orgId;
        try {
          const user = await getUserRepository().getLive(
            orgId as string,
            userId as string,
          );

          if (!user) {
            throw new NotFoundError('User not found');
          }

          res.json(user);
        } catch (error) {
          next(error);
        }
      } catch (error) {
        next(error);
      }
    },
  );

  router.post(
    '/',
    authMiddleware.authenticate,
    requireSessionAuthForFields({ role: isAdminRole }),
    requireScopes(OAuthScopeNames.USER_INVITE),
    ValidationMiddleware.validate(createUserValidationSchema),
    userAdminCheck,
    async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const userController = container.get<UserController>('UserController');
        await userController.createUser(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.patch(
    '/:id/fullname',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.USER_WRITE),
    ValidationMiddleware.validate(updateUserFullNameValidationSchema),
    userAdminOrSelfCheck,
    userExists,
    async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const userController = container.get<UserController>('UserController');
        await userController.updateFullName(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.patch(
    '/:id/firstName',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.USER_WRITE),
    ValidationMiddleware.validate(updateUserFirstNameValidationSchema),
    userAdminOrSelfCheck,
    userExists,
    async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const userController = container.get<UserController>('UserController');
        await userController.updateFirstName(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.patch(
    '/:id/lastName',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.USER_WRITE),
    ValidationMiddleware.validate(updateUserLastNameValidationSchema),
    userAdminOrSelfCheck,
    userExists,
    async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const userController = container.get<UserController>('UserController');
        await userController.updateLastName(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.put(
    '/dp',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.USER_WRITE),
    ...FileProcessorFactory.createBufferUploadProcessor({
      fieldName: 'file',
      allowedMimeTypes: [
        'image/png',
        'image/jpeg',
        'image/jpg',
        'image/webp',
        'image/gif',
      ],
      maxFilesAllowed: 1,
      isMultipleFilesAllowed: false,
      processingType: FileProcessingType.BUFFER,
      maxFileSize: 1024 * 1024,
      strictFileUpload: true,
    }).getMiddleware,
    async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const userController = container.get<UserController>('UserController');
        await userController.updateUserDisplayPicture(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.delete(
    '/dp',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.USER_WRITE),
    async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const userController = container.get<UserController>('UserController');
        await userController.removeUserDisplayPicture(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.get(
    '/dp',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.USER_READ),
    async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const userController = container.get<UserController>('UserController');
        await userController.getUserDisplayPicture(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.patch(
    '/:id/designation',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.USER_WRITE),
    ValidationMiddleware.validate(updateUserDesignationValidationSchema),
    userAdminOrSelfCheck,
    userExists,
    async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const userController = container.get<UserController>('UserController');
        await userController.updateDesignation(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  // A person's own screen language; nobody else's, admins included.
  router.patch(
    '/:id/language',
    authMiddleware.authenticate.bind(authMiddleware),
    requireScopes(OAuthScopeNames.USER_WRITE),
    ValidationMiddleware.validate(updateUserLanguageValidationSchema),
    async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const userController = container.get<UserController>('UserController');
        await userController.updateLanguage(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  // A person's own instructions for the assistant; nobody else's, admins included.
  router.patch(
    '/:id/personal-instructions',
    authMiddleware.authenticate.bind(authMiddleware),
    requireScopes(OAuthScopeNames.USER_WRITE),
    ValidationMiddleware.validate(
      updateUserPersonalInstructionsValidationSchema,
    ),
    async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const userController = container.get<UserController>('UserController');
        await userController.updatePersonalInstructions(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.patch(
    '/:id/email',
    authMiddleware.authenticate,
    requireSessionAuth,
    requireScopes(OAuthScopeNames.USER_WRITE),
    ValidationMiddleware.validate(updateUserEmailValidationSchema),
    userAdminOrSelfCheck,
    userExists,
    emailChangeRateLimiter,
    // Only the owner gets a mail sent; anyone else is refused, and audited, by the controller.
    (req: AuthenticatedUserRequest, res: Response, next: NextFunction) => {
      if (req.user?.userId !== req.params.id) {
        next();
        return;
      }
      void smtpConfigCheck(config.cmBackend, config.scopedJwtSecret)(
        req,
        res,
        next,
      );
    },
    async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const userController = container.get<UserController>('UserController');
        await userController.updateEmail(req, res, next);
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

  // What an invitation needs set up beyond email, asked before the invite panel opens so the admin is asked for it
  // first. A member who may invite is answered too: they get the card that tells them to ask an admin.
  router.get(
    '/invite-readiness',
    authMiddleware.authenticate.bind(authMiddleware),
    requireScopes(OAuthScopeNames.USER_INVITE),
    embeddingGate,
    (_req: Request, res: Response) => {
      res.status(200).json({ ready: true });
    },
  );

  router.get(
    '/:id',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.USER_READ),
    ValidationMiddleware.validate(UserIdValidationSchema),
    userExists,
    async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const userController = container.get<UserController>('UserController');
        await userController.getUserById(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.put(
    '/:id',
    authMiddleware.authenticate,
    requireSessionAuthForFields({ email: true, role: isAdminRole }),
    requireScopes(OAuthScopeNames.USER_WRITE),
    ValidationMiddleware.validate(updateUserValidationSchema),
    userAdminOrSelfCheck,
    userExists,
    emailChangeRateLimiter,
    async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const userController = container.get<UserController>('UserController');
        await userController.updateUser(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.delete(
    '/:id',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.USER_DELETE),
    ValidationMiddleware.validate(DeleteUserValidationSchema),
    userAdminCheck,
    userExistsOrRemoved,
    async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const userController = container.get<UserController>('UserController');
        await userController.deleteUser(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.get(
    '/:id/adminCheck',
    // User-session JWT path (e.g. Python toolsets forwarding the browser token).
    // Auth-service S2S calls use GET /internal/:id/adminCheck with a USER_LOOKUP scoped token.
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.USER_READ),
    ValidationMiddleware.validate(UserIdValidationSchema),
    userAdminCheck,
    async (
      _req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        res.status(200).json({ message: 'User has admin access' });
        return;
      } catch (error) {
        next(error);
      }
    },
  );

  router.post(
    '/bulk/invite',
    authMiddleware.authenticate,
    requireSessionAuthForFields({ role: isAdminRole }),
    requireScopes(OAuthScopeNames.USER_INVITE),
    smtpConfigCheck(config.cmBackend, config.scopedJwtSecret),
    embeddingGate,
    accountTypeCheck,
    ValidationMiddleware.validate(bulkInviteValidationSchema),
    limitInvites((req) =>
      container
        .get<UserController>('UserController')
        .inviteMailOfList(req as AuthenticatedUserRequest),
    ),
    async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const userController = container.get<UserController>('UserController');
        await userController.addManyUsers(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.post(
    '/bulk/invite/check',
    // eslint-disable-next-line @typescript-eslint/unbound-method -- AuthMiddleware binds authenticate in its constructor
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.USER_INVITE),
    accountTypeCheck,
    ValidationMiddleware.validate(bulkInviteCheckValidationSchema),
    async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const userController = container.get<UserController>('UserController');
        await userController.checkInviteStatus(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.post(
    '/bulk/invite/upload',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.USER_INVITE),
    smtpConfigCheck(config.cmBackend, config.scopedJwtSecret),
    embeddingGate,
    accountTypeCheck,
    ...FileProcessorFactory.createBufferUploadProcessor({
      fieldName: 'file',
      allowedExtensions: ['csv', 'xlsx', 'xls'],
      allowedMimeTypes: [
        'text/csv',
        'application/vnd.ms-excel',
        'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        'application/octet-stream',
      ],
      maxFilesAllowed: 1,
      isMultipleFilesAllowed: false,
      processingType: FileProcessingType.BUFFER,
      maxFileSize: 5 * 1024 * 1024,
      strictFileUpload: true,
    }).getMiddleware,
    // After the upload parser, so the form fields are in the body when the guard reads them.
    requireSessionAuthForFields({ role: isAdminRole }),
    limitInvites((req) =>
      container
        .get<UserController>('UserController')
        .inviteMailOfFile(req as AuthenticatedUserRequest),
    ),
    async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const userController = container.get<UserController>('UserController');
        await userController.addManyUsersFromFile(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.post(
    '/:id/resend-invite',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.USER_INVITE),
    ValidationMiddleware.validate(UserIdValidationSchema),
    smtpConfigCheck(config.cmBackend, config.scopedJwtSecret),
    embeddingGate,
    accountTypeCheck,
    limitInvites((req) =>
      container
        .get<UserController>('UserController')
        .inviteMailOfUser(req as AuthenticatedUserRequest),
    ),
    async (
      req: AuthenticatedUserRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const userController = container.get<UserController>('UserController');
        await userController.resendInvite(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  router.post(
    '/updateAppConfig',
    authMiddleware.scopedTokenValidator(TokenScopes.FETCH_CONFIG),
    async (
      _req: AuthenticatedServiceRequest,
      res: Response,
      next: NextFunction,
    ) => {
      try {
        const updatedConfig: AppConfig = await loadAppConfig();

        container
          .rebind<AppConfig>('AppConfig')
          .toDynamicValue(() => updatedConfig);

        // Rebind services depending on AppConfig
        container.rebind<MailService>('MailService').toDynamicValue(() => {
          return new MailService(
            updatedConfig,
            logger,
            container.get<MailProducer>(MailProducer),
          );
        });

        container.rebind<AuthService>('AuthService').toDynamicValue(() => {
          return new AuthService(updatedConfig);
        });

        // Rebind controllers, through the container's own factories when it has them so the
        // deletion services they were composed with survive the update (ORGDEL).
        const orgControllerFor: OrgControllerFactory = container.isBound(
          ORG_CONTROLLER_FACTORY,
        )
          ? container.get<OrgControllerFactory>(ORG_CONTROLLER_FACTORY)
          : (config) =>
              new OrgController(
                config,
                container.get<MailService>('MailService'),
                logger,
                container.get<EntitiesEventProducer>('EntitiesEventProducer'),
              );
        const userControllerFor: UserControllerFactory = container.isBound(
          USER_CONTROLLER_FACTORY,
        )
          ? container.get<UserControllerFactory>(USER_CONTROLLER_FACTORY)
          : (config) =>
              new UserController(
                config,
                container.get<MailService>('MailService'),
                container.get<AuthService>('AuthService'),
                logger,
                container.get<EntitiesEventProducer>('EntitiesEventProducer'),
                container.get<NotificationProducer>('NotificationProducer'),
              );
        container
          .rebind<OrgController>('OrgController')
          .toDynamicValue(() => orgControllerFor(updatedConfig));
        container
          .rebind<UserController>('UserController')
          .toDynamicValue(() => userControllerFor(updatedConfig));
        res.status(200).json({
          message: 'User configuration updated successfully',
        });
        return;
      } catch (error) {
        next(error);
      }
    },
  );

  router.get(
    '/graph/list',
    authMiddleware.authenticate,
    requireScopes(OAuthScopeNames.USER_READ),
    ValidationMiddleware.validate(listUsersGraphValidationSchema),
    async (req: Request, res: Response, next: NextFunction) => {
      try {
        const userController = container.get<UserController>('UserController');
        await userController.listUsers(req, res, next);
      } catch (error) {
        next(error);
      }
    },
  );

  return router;
}
