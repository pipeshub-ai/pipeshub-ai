import { erasureOnDelete } from '../../agent-harness/config';
import {
  INBOX_ERASER,
  type InboxEraser,
} from '../../agent-harness/ports/inbox';
import {
  ENGINE_SIGNIN_ERASER,
  type EngineSignInEraser,
} from '../../agent-harness/ports/engine-signins';
import {
  PERSONAL_INSTANCE_ERASER,
  type PersonalInstanceEraser,
} from '../../agent-harness/ports/personal-instances';
import { currentOrgContext } from '../../../libs/context/orgContext';
import { emitPlatformEvent } from '../../../libs/platform-events';
import type { InviteMail } from '../../../libs/middlewares/invite-mail-limit.middleware';
import { Response, NextFunction } from 'express';
import {
  SCHEDULE_ERASER,
  ScheduleEraser,
} from '../../agent-harness/ports/schedules';
import {
  AuthenticatedServiceRequest,
  AuthenticatedUserRequest,
} from '../../../libs/middlewares/types';
import {
  passOnWithProjects,
  PRINCIPAL_DELETION,
  PrincipalDeletionService,
} from '../services/principal-deletion.service';
import { idOf, isValidId } from '../../../libs/repositories/ids';
import { UniqueConstraintError } from '../../../libs/repositories/errors';
import { getSlackUserLinkRepository } from '../../../libs/repositories/slack-user-link';
import { getUserRepository } from '../../../libs/repositories/user';
import { audit } from '../../../libs/services/audit';
import { classifyError, levelFor } from '../../../libs/utils/error-class';
import { withCause } from '../../../libs/errors/base.error';
import {
  auditMemberships,
  auditUserChange,
  auditUserRefusal,
  foundGroupIds,
  userRefusal,
} from '../utils/user-audit';
import type {
  UserDto,
  DirectoryQuery,
  TimeRange,
} from '../../../libs/repositories/user';
import { getGroupRepository } from '../../../libs/repositories/group';
import { getCredentialRepository } from '../../../libs/repositories/credential';
import { getActivityRepository } from '../../../libs/repositories/activity';
import { OWNER_DEACTIVATED } from '../../../libs/repositories/oauth-token';
import { getPictureRepository } from '../../../libs/repositories/picture';
import {
  assertRasterImage,
  decodeUploadedImage,
  readImageUpload,
  sharp,
} from '../../../libs/utils/image.utils';
import {
  fetchConfigJwtGenerator,
  jwtGeneratorForNewAccountPassword,
  jwtGeneratorForValidateEmailLink,
  mailJwtGenerator,
} from '../../../libs/utils/createJwt';
import { getBrandConfig } from '../../../libs/branding';
import {
  BadRequestError,
  ConflictError,
  ForbiddenError,
  InternalServerError,
  LargePayloadError,
  NotFoundError,
  BadGatewayError,
  ServiceUnavailableError,
  UnauthorizedError,
} from '../../../libs/errors/http.errors';
import { markClientSafe } from '../../../libs/errors/reader-friendly';
import { inject, injectable, optional } from 'inversify';
import {
  PRINCIPAL_DEACTIVATION,
  type PrincipalDeactivationPort,
} from '../../agent-harness/application/principal-deactivation';
import {
  oauthUserTokenRevoker,
  USER_TOKEN_REVOKER,
  type UserTokenRevoker,
} from '../services/user-token-revoker';
import {
  MODEL_ACCOUNT_ERASER,
  ModelAccountEraser,
} from '../../agent-harness/ports/model-accounts';
import {
  MEMORY_ERASER,
  MemoryEraser,
} from '../../agent-harness/ports/memory-store';
import {
  DATA_ERASER_EXTENSION,
  DataEraserExtension,
} from '../../agent-harness/ports/data-eraser-extension';
import { MailService, mailFailureError } from '../services/mail.service';
import {
  EntitiesEventProducer,
  Event,
  EventType,
  UserAddedEvent,
  UserUpdatedEvent,
  SyncAction,
} from '../services/entity_events.service';
import { Logger } from '../../../libs/services/logger.service';
import { AppConfig } from '../../tokens_manager/config/config';
import {
  assertReservedEmailDomainBelongsToServiceAccount,
  assertServiceAccountRole,
  isServiceAccountEmail,
} from '../constants/service-account.constants';
import {
  addWithSeats,
  getSeatGuard,
  SeatsFullError,
} from '../../../libs/edition/seat-guard';
import type {
  GraphUserListResponse,
  UserGroupSummary,
} from '../types/user_management.types';
import {
  isUserOrgAdmin,
  toDisplayUserRole,
  normalizeUserRole,
  resolveOptionalUserRole,
  saveUserEnsuringOrgRetainsAdmin,
  saveUserEnsuringAdminCap,
  createUserEnsuringAdminCap,
  assertCanPromoteAdmin,
  writeEnsuringAdminCap,
} from '../services/user-admin.service';
import {
  createUnitOfWork,
  unitsAreAtomic,
} from '../../../libs/repositories/doc-store';
import type { Tx } from '../../../libs/repositories/uow';
import { safeParsePagination } from '../../../utils/safe-integer';
import { buildPaginationMetadata } from '../../enterprise_search/utils/utils';
import { AuthService } from '../services/auth.service';
import { getOrgRepository } from '../../../libs/repositories/org';
import {
  prepareStartingPassword,
  saveStartingCredential,
} from '../services/starting-password.service';
import {
  releaseRemovedSampleAddress,
  isDemoAccountEmail,
} from '../services/demo-accounts.service';

export {
  DEMO_ACCOUNT_DOMAIN,
  isDemoAccountEmail,
} from '../services/demo-accounts.service';
import { userActivitiesType } from '../../../libs/utils/userActivities.utils';
import { AICommandOptions } from '../../../libs/commands/ai_service/ai.service.command';
import { AIServiceCommand } from '../../../libs/commands/ai_service/ai.service.command';
import * as XLSX from 'xlsx';
import { FileBufferInfo } from '../../../libs/middlewares/file_processor/fp.interface';
import { SESSION_ONLY_MESSAGE } from '../../../libs/middlewares/require-session-auth.middleware';
import {
  NotificationProducer,
  EventType as NotificationEventType,
} from '../../notification/service/notification.producer';
import { NotificationContainer } from '../../notification/container/notification.container';
import type { NotificationEventPayload } from '../../notification/service/notification.producer';
import { HttpMethod } from '../../../libs/enums/http-methods.enum';
import { HTTP_STATUS } from '../../../libs/enums/http-status.enum';
import {
  validateNoFormatSpecifiers,
  validateNoXSS,
} from '../../../utils/xss-sanitization';
import { inInstallOrg } from '../../../libs/repositories/identity/install-org';
import { conversationExtensions } from '../../enterprise_search/services/conversation/conversation-extensions';
import {
  giveBackDashboards,
  giveBackProjects,
  handOverDashboards,
  handOverProjects,
  leaveGroups,
  leaveProjects,
  handOverUserApps,
  planHandOver,
  projectCollections,
  clearEarlierPassword,
  removedByDelete,
  type RemovalStep,
  endEarlierAccess,
  revokeUserAccess,
  revokeUserSessions,
  rotateCreatorClientSecrets,
  runRemovalSteps,
  withActiveHeir,
  withProjectsLeft,
  userDeletedEvent,
  removedAt,
} from '../services/user-lifecycle.service';
import { checkOwnedSoon } from '../../projects/services/project-access-mark';
import {
  ProjectFileAccessService,
  type TakenAccess,
} from '../services/project-file-access.service';
import {
  closeBeforeReturn,
  RETURN_NOT_READY,
} from '../services/account-return.service';
import {
  withoutHiddenEmail,
  withoutOthersInstructions,
} from '../utils/hide-email';
import { minuteBucket } from '../../notification/registry/audiences';
import { notify } from '../../notification/registry/notifier';
import { eventIsLive } from '../../notification/registry/notification-emitter';
import {
  AUTH_ACCOUNT_UNLOCKED,
  USER_REMOVED,
} from '../../notification/registry/security-events';
import {
  USER_ROLE_CHANGED,
  USER_ROLE_CHANGED_ADMINS,
  notifyOwner,
} from '../../notification/registry/account-events';
import { notifyConfigChanged } from '../../notification/registry/config-events';

// What the auth service reads from an email lookup: the session and refresh
// tokens it issues, the sign-in checks, and the first-login update.
export const USER_LOOKUP_FIELDS =
  '_id orgId email fullName role hasLoggedIn isDisabled';

export { withoutHiddenEmail };

export const USER_LOOKUP_EMAIL_MISMATCH_MESSAGE =
  'This lookup token was issued for a different email address.';

/**
 * Only the account's owner may change its email address.
 *
 * Connector permissions attach to the address, so an admin who could move a
 * colleague's account to an address they control could reset its password,
 * sign in, and read everything the colleague is allowed to see — then move
 * it back. Verifying the new address does not help, because the admin
 * chooses it. An invitation sent to the wrong address is fixed by deleting
 * it and inviting again, which never carries a credential.
 */
function assertEmailChangeIsSelf(
  actorUserId: unknown,
  targetUserId: unknown,
): void {
  const actor = typeof actorUserId === 'string' ? actorUserId : '';
  const target = typeof targetUserId === 'string' ? targetUserId : '';
  const isSelf =
    actor !== '' &&
    target !== '' &&
    isValidId(actor) &&
    actor.toLowerCase() === target.toLowerCase();
  if (!isSelf) {
    throw userRefusal(
      new ForbiddenError(
        'Only the account owner can change its email address. To fix an invitation sent to the wrong address, delete it and invite again.',
      ),
      'not_self',
    );
  }
}

// Addresses are stored lowercased; compare the way they're stored.
function normalizedEmail(value: unknown): string {
  return typeof value === 'string' ? value.toLowerCase().trim() : '';
}

// `[from, to)` from two epoch-millisecond query values; undefined when neither is set.
function timeRange(from: unknown, to: unknown): TimeRange | undefined {
  const at = (value: unknown): Date | undefined =>
    typeof value === 'string' && /^-?\d+$/.test(value)
      ? new Date(Number(value))
      : undefined;
  const range: TimeRange = { from: at(from), to: at(to) };
  return range.from || range.to ? range : undefined;
}

export const MAX_BULK_INVITE = 1000;
const NO_INVITE_MAIL: InviteMail = { count: 0, to: [] };
export const USER_DEACTIVATE_NOT_FINISHED =
  'The account is deactivated, but some of its work could not be stopped just now. Deactivate it again to finish.';
export const USER_DEACTIVATE_NOT_RECORDED =
  "We couldn't deactivate this user just now. Nothing was changed; please try again in a moment.";
export const USER_REACTIVATED_MESSAGE =
  'User reactivated. Their schedules stay paused until they resume them, and their access tokens must be created again.';
export const USER_REACTIVATE_NOT_FINISHED =
  "The user is reactivated, but agents can't act for them yet. Deactivate and reactivate them again to finish.";

export const USER_DELETE_NOT_RECORDED =
  "We couldn't delete this user just now. They are still a member; please try again in a moment.";
export const USERS_NOT_RESTORED =
  "We couldn't bring the people you invited back just now. Please try again in a moment.";
export const USER_DELETE_STOPPED =
  "We couldn't delete this user just now. They are still a member; please check their access to project files.";

/** What an invite finds at an address. The same tests as `processInvites`: a started erasure refuses the invite. */
const inviteAddressStatus = (
  user: UserDto,
): 'member' | 'invited' | 'removed' | 'erasing' => {
  if (user.isDeleted) {
    return user.purge?.requestedAt === undefined ? 'removed' : 'erasing';
  }
  return user.hasLoggedIn ? 'member' : 'invited';
};

export const USER_BEING_PURGED =
  'This account is being permanently deleted; try again later.';
export const USER_PROMOTED_DURING_DELETE =
  'This user was made an admin while being deleted, so the account was kept.';

// Linear-time email check: each segment excludes its following separator
// (`@`/`.`), so there is no ambiguous backtracking (avoids ReDoS). The local
// part also refuses quoting and list punctuation, so a spreadsheet formula such
// as `=HYPERLINK("http://x","a@b.co")` split at its comma is not an address.
const EMAIL_REGEX =
  /^[^\s@"(),:;<>[\]\\`]+@(?:[\p{L}\p{N}-]+\.)+[\p{L}\p{N}-]{2,}$/u;
// RFC 5321 caps a forward path at 254 characters.
const MAX_EMAIL_LENGTH = 254;

export function isValidEmail(email: unknown): boolean {
  return (
    typeof email === 'string' &&
    email.length <= MAX_EMAIL_LENGTH &&
    EMAIL_REGEX.test(email)
  );
}

/** The accounts an invite's grant restored and created. */
interface InviteGrant {
  restoredUsers: UserDto[];
  newUsers: UserDto[];
}

/** Why a member's invite leaves a removed person out: only an admin removes people, so only an admin brings them back. */
export const RESTORE_NEEDS_ADMIN =
  'Only an admin can bring back a person who was removed. Ask an admin to invite them.';

/** One reason for the addresses an invite refused: each of those given, once. */
export const refusedBecause = (
  ...reasons: (string | undefined)[]
): string | undefined =>
  [...new Set(reasons.filter((reason) => reason !== undefined))].join(' ') ||
  undefined;

export interface InviteResult {
  invited: number;
  restored: number;
  reinvited: number;
  alreadyActive: number;
  mailFailed: string[];
  mailErrorCode?: number;
  limitExceededRestorations?: string[];
  /** Addresses not added or restored because the licence has no seat left, and why. */
  refused: string[];
  refusedReason?: string;
  /** Addresses of removed accounts that stay removed, as their earlier access could not be ended: invite them again. */
  notRestored: string[];
}

// The store names the violated key; only the email key is a duplicate address.
// A caught value can be anything, null or undefined included.
function isDuplicateEmailKeyError(error: unknown): boolean {
  return (
    error instanceof UniqueConstraintError &&
    String(error.metadata?.key ?? '')
      .split(',')
      .includes('email')
  );
}

/**
 * Refuses an email change to an address the organisation cannot give this account. An account
 * removed from the organisation still holds its address (the unique index covers removed rows),
 * so the confirmation link could never be applied: say so here, before one is mailed.
 */
async function assertEmailFreeForChange(
  orgId: string,
  newEmail: string,
  userId: string,
): Promise<void> {
  const users = getUserRepository();
  if (await users.emailTakenByOther(orgId, newEmail, userId)) {
    throw userRefusal(
      new BadRequestError('Email already exists for another user'),
      'email_taken',
    );
  }
  if (await users.hasRemovedAccount(orgId, newEmail)) {
    throw userRefusal(
      new BadRequestError(
        'This email belongs to an account that was removed. Restore that account or use another address.',
      ),
      'email_taken',
    );
  }
}

@injectable()
export class UserController {
  constructor(
    @inject('AppConfig') protected config: AppConfig,
    @inject('MailService') protected mailService: MailService,
    @inject('AuthService') protected authService: AuthService,
    @inject('Logger') protected logger: Logger,
    @inject('EntitiesEventProducer')
    protected eventService: EntitiesEventProducer,
    @inject('NotificationProducer')
    protected notificationProducer: NotificationProducer,
    @inject(MODEL_ACCOUNT_ERASER)
    @optional()
    protected modelAccounts: ModelAccountEraser | null = null,
    @inject(SCHEDULE_ERASER)
    @optional()
    protected schedules: ScheduleEraser | null = null,
    @inject(MEMORY_ERASER)
    @optional()
    protected memories: MemoryEraser | null = null,
    @inject(ENGINE_SIGNIN_ERASER)
    @optional()
    protected engineSignIns: EngineSignInEraser | null = null,
    @inject(PRINCIPAL_DELETION)
    @optional()
    protected principalDeletion: PrincipalDeletionService | null = null,
    @inject(PERSONAL_INSTANCE_ERASER)
    @optional()
    protected personalInstances: PersonalInstanceEraser | null = null,
    @inject(DATA_ERASER_EXTENSION)
    @optional()
    protected extension: DataEraserExtension | null = null,
    @inject(PRINCIPAL_DEACTIVATION)
    @optional()
    protected deactivation: PrincipalDeactivationPort | null = null,
    @inject(USER_TOKEN_REVOKER)
    @optional()
    protected tokenRevoker: UserTokenRevoker | null = null,
    @inject(INBOX_ERASER)
    @optional()
    protected inbox: InboxEraser | null = null,
  ) {}

  async getAllUsers(
    req: AuthenticatedUserRequest,
    res: Response,
  ): Promise<void> {
    const {
      page: pageParam,
      limit: limitParam,
      search,
      hasLoggedIn,
      isBlocked,
      isDisabled,
      groupIds,
      includeServiceAccounts,
      joinedFrom,
      joinedTo,
      lastActiveFrom,
      lastActiveTo,
    } = req.query;

    const orgId = req.user?.orgId as string;
    const { page, limit, skip } = safeParsePagination(
      (pageParam as string) ?? '1',
      limitParam as string,
      1,
      25,
      100,
    );

    // This is the list of people. Service accounts are users in every way the
    // permission graph cares about, but they are managed in their own admin
    // screen, and listing them here by default has consequences beyond the
    // cosmetic: they can never log in, so they would sit in the pending-invite
    // set forever and be swept into bulk invite actions aimed at colleagues
    // who have not signed in yet.
    //
    // The screens that choose who belongs to a group or a team are the
    // exception, because membership is how a service account is given anything
    // to read, and the create panel tells an administrator to grant access
    // that way. They ask for them explicitly, so no other caller changes
    // behaviour. Each returned record carries its `kind`, which is what lets
    // those screens mark a machine identity rather than let it pass for a
    // colleague.
    //
    // Asking is not enough on its own. This route is authenticated but not
    // admin-only, and `requireScopes` does nothing for a session token, so
    // without the check below any signed-in colleague could list every service
    // account in the organisation and the groups it belongs to. The screen
    // that lists them already requires an administrator, and so does putting
    // one in a group, so honouring the flag for anyone else would hand out
    // through this route what the other one refuses.
    // Compared rather than stringified: a query value can arrive as an array
    // or an object, and only the exact string opts in.
    const wantsServiceAccounts = includeServiceAccounts === 'true';
    const maySeeServiceAccounts =
      wantsServiceAccounts &&
      req.user?.userId !== undefined &&
      (await isUserOrgAdmin(req.user.userId as string, orgId));

    const query: DirectoryQuery = {
      skip,
      limit,
      includeServiceAccounts: maySeeServiceAccounts,
    };

    if (search) {
      query.search = String(search);
    }

    // Status filters: hasLoggedIn, isBlocked and isDisabled
    // With isBlocked=true or isDisabled=true, either condition matches.
    if (hasLoggedIn !== undefined && hasLoggedIn !== '') {
      query.hasLoggedIn = String(hasLoggedIn) === 'true';
    }
    if (isBlocked !== undefined && isBlocked !== '') {
      query.blocked = String(isBlocked) === 'true';
    }
    if (isDisabled !== undefined && isDisabled !== '') {
      query.disabled = isDisabled === 'true';
    }

    // groupIds filter: restrict to users belonging to any of the specified groups
    if (groupIds) {
      const gids = String(groupIds).split(',').filter(Boolean);
      if (gids.length > 0) {
        query.groupIds = gids;
      }
    }

    // Date filters narrow the query itself, so the total and the pages agree.
    const createdAt = timeRange(joinedFrom, joinedTo);
    if (createdAt) query.createdAt = createdAt;
    const lastActive = timeRange(lastActiveFrom, lastActiveTo);
    if (lastActive) query.lastActive = lastActive;

    const { rows: mongoUsers, total: totalCount } =
      await getUserRepository().listDirectory(orgId, query);

    const userIds = mongoUsers.map((u) => u._id);

    // Enrich with profile pictures, groups, blocked status and last activity
    const [dpDocs, groupDocs, blockedIds, activeTimes] =
      userIds.length > 0
        ? await Promise.all([
            getPictureRepository().listSet(orgId, userIds),
            getGroupRepository().summariesForUsers(orgId, userIds),
            getCredentialRepository().blockedUserIds(orgId, userIds),
            getActivityRepository().lastActive(orgId, userIds),
          ])
        : [[], [], [], []];
    const lastActiveAt = new Map(
      activeTimes.map((a) => [a.userId, a.at.getTime()]),
    );

    const dpMap = new Map<string, string>();
    for (const dp of dpDocs) {
      if (dp.userId && dp.pic) {
        const mime = dp.mimeType || 'image/jpeg';
        dpMap.set(dp.userId, `data:${mime};base64,${dp.pic}`);
      }
    }

    const blockedUserIds = new Set<string | undefined>(blockedIds);

    // Build per-user group data
    const userGroupsMap = new Map<
      string,
      { _id: string; name: string; type: string }[]
    >();
    for (const g of groupDocs) {
      for (const uid of g.users) {
        const uidStr = uid;
        if (!userGroupsMap.has(uidStr)) userGroupsMap.set(uidStr, []);
        userGroupsMap
          .get(uidStr)!
          .push({ _id: g._id, name: g.name, type: g.type });
      }
    }

    const enrichedUsers = mongoUsers.map((u) => {
      const uid = u._id;
      const timestamps = u as typeof u & { createdAt?: Date; updatedAt?: Date };
      const groups = userGroupsMap.get(uid) ?? [];
      return {
        id: uid,
        userId: uid,
        orgId: u.orgId,
        name: u.fullName,
        email: u.email,
        // Carried through so a caller that asked for service accounts can tell
        // them apart. Without it the picker offers a machine identity with
        // nothing to mark it, which is worse than not offering it at all.
        kind: u.kind,
        isActive:
          !blockedUserIds.has(uid) &&
          u.isDisabled !== true &&
          (u.hasLoggedIn ?? false),
        hasLoggedIn: u.hasLoggedIn ?? false,
        isBlocked: blockedUserIds.has(uid),
        isDisabled: u.isDisabled === true,
        createdAtTimestamp: timestamps.createdAt
          ? new Date(timestamps.createdAt).getTime()
          : undefined,
        updatedAtTimestamp: timestamps.updatedAt
          ? new Date(timestamps.updatedAt).getTime()
          : undefined,
        lastActiveTimestamp: lastActiveAt.get(uid),
        profilePicture: dpMap.get(uid),
        role: toDisplayUserRole(u.role),
        groupCount: groups.filter((g) => g.type !== 'everyone').length,
        userGroups: groups,
      };
    });

    res.status(200).json({
      users: enrichedUsers.map((u) =>
        withoutOthersInstructions(withoutHiddenEmail(u), req.user?.userId),
      ),
      pagination: buildPaginationMetadata(totalCount, page, limit),
    });
  }

  async getAllUsersWithGroups(
    req: AuthenticatedUserRequest,
    res: Response,
  ): Promise<void> {
    const { includeServiceAccounts } = req.query;
    const orgId = req.user?.orgId as string;

    // The same rule as getAllUsers above, for the same reason, and it matters
    // more here: this route returns each user's `userId` together with the
    // groups they belong to, and `userId` is exactly what an agent stores when
    // it is bound to a service account. Left open, any signed-in member could
    // read off the id of an account an administrator put in a sensitive group
    // and then bind an agent to it. Admin-only, and only when asked for, so no
    // existing caller changes behaviour — the people table does not ask.
    const wantsServiceAccounts = includeServiceAccounts === 'true';
    const maySeeServiceAccounts =
      wantsServiceAccounts &&
      req.user?.userId !== undefined &&
      (await isUserOrgAdmin(String(req.user.userId), String(orgId)));

    const users = await getUserRepository().listWithGroups(orgId, {
      includeServiceAccounts: maySeeServiceAccounts,
    });

    res.status(200).json(users);
  }

  async getUserById(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ) {
    const userId = req.params.id;
    const orgId = req.user?.orgId;
    try {
      const user = await getUserRepository().getLive(
        orgId as string,
        userId as string,
      );

      if (!user) {
        throw new NotFoundError('User not found');
      }

      // A service account is a user record, so it would be returned here like
      // anyone else — including its `userId`, which is what binds an agent to
      // it. The screens that manage these accounts are admin-only and so is
      // the list of them, so this answers the way it would for an id that is
      // not there. Checked after the read rather than filtered into it, so the
      // ordinary case still costs one query.
      if (
        user.kind === 'service' &&
        !(
          req.user?.userId !== undefined &&
          (await isUserOrgAdmin(String(req.user.userId), String(orgId)))
        )
      ) {
        throw new NotFoundError('User not found');
      }

      res.json(
        withoutOthersInstructions(withoutHiddenEmail(user), req.user?.userId),
      );
    } catch (error) {
      next(error);
    }
  }

  async unblockUser(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const userId = req.params.id;
      const orgId = req.user?.orgId;

      if (!userId) {
        throw new BadRequestError('userId must be provided');
      }

      if (!orgId) {
        throw new BadRequestError('orgId must be provided');
      }

      const unblocked = await getCredentialRepository().unblock(
        userId,
        orgId as string,
      );

      if (!unblocked) {
        throw new BadRequestError('User not found or not blocked');
      }

      audit('auth.account.unlock', {
        target: userId,
        targetIsUser: true,
        outcome: 'success',
        reason: 'admin',
      });
      void notify(AUTH_ACCOUNT_UNLOCKED, {
        orgId: orgId as string,
        recipientUserIds: [userId],
        data: { userId, bucket: minuteBucket() },
      });
      res.status(200).json({
        message: 'User unblocked successfully',
      });
    } catch (error) {
      next(error);
    }
  }

  /**
   * SEC-AZ-08: switches a member's account off. The account is marked disabled
   * first, so sign-in, token minting, admission and schedule firings refuse
   * them from then on; then what was already handed out is stopped: their
   * tokens revoked, their harness runs cancelled, their schedules paused. A
   * failure there leaves the account disabled and answers a retry, which runs
   * the whole of it again.
   */
  async deactivateUser(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const caller = req.user;
      if (!caller?.orgId) throw new UnauthorizedError('Unauthorized');
      const callerId = String(caller.userId ?? caller._id);
      const user = await getUserRepository().getLive(
        String(caller.orgId),
        String(req.params.id),
      );
      if (!user) throw new NotFoundError('User not found');
      const userId = user._id;
      if (userId === callerId) {
        throw new BadRequestError('You cannot deactivate your own account');
      }
      // A stored user may lack an email, whatever the DTO type says.
      const stored: { email?: string } = user;
      if (isServiceAccountEmail(stored.email ?? '')) {
        throw new BadRequestError(
          'Service accounts are turned off from their own settings',
        );
      }
      // Fail closed as delete does: only explicit members (an admin is demoted first).
      if (user.role !== 'member') {
        throw new BadRequestError(
          'User cannot be deactivated. Please demote the user from admin first.',
        );
      }
      const orgId = user.orgId;

      if (user.isDisabled !== true) {
        // Recorded before the switch: it ends the sessions issued before it,
        // and keeps them ended after a reactivation.
        try {
          await getActivityRepository().record({
            orgId,
            userId,
            email: user.email,
            activityType: userActivitiesType.ACCOUNT_DISABLED,
            ipAddress: req.ip ?? '',
          });
        } catch (activityError) {
          this.logger.error('Deactivation not recorded; nothing was changed', {
            userId,
            error:
              activityError instanceof Error
                ? activityError.message
                : String(activityError),
          });
          throw markClientSafe(
            new ServiceUnavailableError(USER_DEACTIVATE_NOT_RECORDED),
          );
        }
        // False: somebody else removed or deactivated the account meanwhile.
        if (await getUserRepository().suspend(orgId, userId))
          emitPlatformEvent('user.deactivated', { orgId, userId });
      }
      // On every attempt, so a retry after a failed publish still reaches the graph.
      try {
        await this.publishAccountDisabled(user, true);
      } catch (publishError) {
        this.logger.error('Deactivation not sent to the graph', {
          userId,
          error:
            publishError instanceof Error
              ? publishError.message
              : String(publishError),
        });
        throw markClientSafe(
          new ServiceUnavailableError(USER_DEACTIVATE_NOT_FINISHED),
        );
      }

      const counts = await this.stopWorkOf(orgId, userId, callerId);
      res.status(200).json({
        message: 'User deactivated',
        cancelledRuns: counts.cancelledRuns,
        pausedSchedules: counts.pausedSchedules,
      });
    } catch (error) {
      next(error);
    }
  }

  /**
   * Tells the permission graph a person's account was switched off or on. The
   * graph has no other way to learn it, and the agent checks that read it (the
   * person asking, an agent's creator) would otherwise keep a deactivated
   * person live. Carries the fields a profile update sends, since the
   * consumer writes the event over the stored node.
   */
  protected async publishAccountDisabled(
    user: UserDto,
    disabled: boolean,
  ): Promise<void> {
    const payload: UserUpdatedEvent = {
      orgId: user.orgId,
      userId: user._id,
      fullName: user.fullName,
      ...(user.firstName ? { firstName: user.firstName } : {}),
      ...(user.lastName ? { lastName: user.lastName } : {}),
      ...(user.designation ? { designation: user.designation } : {}),
      email: user.email,
      isDisabled: disabled,
    };
    await this.eventService.start();
    await this.eventService.publishEvent({
      eventType: EventType.UpdateUserEvent,
      timestamp: Date.now(),
      payload,
    });
    await this.eventService.stop();
  }

  /** What a disabled person still has running or handed out; every step idempotent. */
  protected async stopWorkOf(
    orgId: string,
    userId: string,
    byUserId: string,
  ): Promise<{ cancelledRuns: number; pausedSchedules: number }> {
    try {
      await revokeUserSessions(orgId, userId, 'user_deactivated');
      await (
        this.tokenRevoker ?? oauthUserTokenRevoker
      ).revokeEveryTokenForUser(userId, OWNER_DEACTIVATED);
      await rotateCreatorClientSecrets(orgId, userId);
      return (
        (await this.deactivation?.deactivate(orgId, userId, byUserId)) ?? {
          cancelledRuns: 0,
          pausedSchedules: 0,
        }
      );
    } catch (error) {
      this.logger.error(
        'Deactivation not finished; the account stays disabled',
        {
          orgId,
          userId,
          error: error instanceof Error ? error.message : String(error),
        },
      );
      throw markClientSafe(
        new ServiceUnavailableError(USER_DEACTIVATE_NOT_FINISHED),
      );
    }
  }

  /**
   * Switches a deactivated member back on. Nothing they had resumes: their
   * schedules stay paused for them to resume, their tokens stay revoked, their
   * cancelled runs stay cancelled, and sessions from before stay ended.
   */
  async reactivateUser(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const caller = req.user;
      if (!caller?.orgId) throw new UnauthorizedError('Unauthorized');
      const user = await getUserRepository().getLive(
        String(caller.orgId),
        String(req.params.id),
      );
      if (!user) throw new NotFoundError('User not found');
      // A stored user may lack an email, whatever the DTO type says.
      const stored: { email?: string } = user;
      if (isServiceAccountEmail(stored.email ?? '')) {
        throw new BadRequestError(
          'Service accounts are turned on from their own settings',
        );
      }
      if (user.isDisabled !== true) {
        throw new BadRequestError('User is not deactivated');
      }
      await closeBeforeReturn(this.config, user.orgId, [user._id]);
      await getActivityRepository().record({
        orgId: user.orgId,
        userId: user._id,
        email: user.email,
        activityType: userActivitiesType.ACCOUNT_ENABLED,
        ipAddress: req.ip ?? '',
      });
      // False: suspended again since it was closed above.
      if (!(await getUserRepository().reinstate(user.orgId, user._id)))
        throw new ServiceUnavailableError(RETURN_NOT_READY);
      try {
        await this.publishAccountDisabled(user, false);
      } catch (publishError) {
        this.logger.error('Reactivation not sent to the graph', {
          userId: user._id,
          error:
            publishError instanceof Error
              ? publishError.message
              : String(publishError),
        });
        throw markClientSafe(
          new ServiceUnavailableError(USER_REACTIVATE_NOT_FINISHED),
        );
      }
      await checkOwnedSoon(user.orgId, user._id);
      res.status(200).json({ message: USER_REACTIVATED_MESSAGE });
    } catch (error) {
      next(error);
    }
  }

  async getUserEmailByUserId(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ) {
    const userId = req.params.id;
    const orgId = req.user?.orgId;
    try {
      const user = await getUserRepository().getEmail(
        orgId as string,
        userId as string,
      );

      if (!user) {
        throw new NotFoundError('User not found');
      }

      res.json({ email: user.email });
    } catch (error) {
      next(error);
    }
  }

  async getUsersByIds(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const { userIds }: { userIds: string[] } = req.body;

      // Validate if userIds is an array and not empty
      if (!userIds || !Array.isArray(userIds) || userIds.length === 0) {
        throw new BadRequestError(
          'userIds must be provided as a non-empty array',
        );
      }

      const invalidIds = userIds.filter((id) => !isValidId(id));
      if (invalidIds.length > 0) {
        throw new BadRequestError(
          'userIds must contain valid MongoDB ObjectIds',
        );
      }

      const orgId = req.user?.orgId;

      const found = await getUserRepository().listLiveByIds(
        orgId as string,
        userIds,
      );

      // Same rule as getUserById: a service account is a user record and would
      // come back here like anyone else, carrying the `userId` that binds an
      // agent to it. Callers ask this for the people behind agents, chats and
      // shares, so in practice nothing is dropped — and the admin lookup only
      // happens when a service account actually turns up.
      const hasServiceAccount = found.some((u) => u.kind === 'service');
      const maySeeServiceAccounts =
        hasServiceAccount &&
        req.user?.userId !== undefined &&
        (await isUserOrgAdmin(String(req.user.userId), String(orgId)));
      const users =
        hasServiceAccount && !maySeeServiceAccounts
          ? found.filter((u) => u.kind !== 'service')
          : found;

      const userIdStrs = users.map((u) => u._id);
      const dpMap = new Map<string, string>();
      if (orgId && userIdStrs.length > 0) {
        const dpDocs = await getPictureRepository().listSet(
          orgId as string,
          userIdStrs,
        );
        for (const dp of dpDocs) {
          if (dp.userId && dp.pic) {
            const mime = dp.mimeType || 'image/jpeg';
            dpMap.set(dp.userId, `data:${mime};base64,${dp.pic}`);
          }
        }
      }

      const enrichedUsers = users.map((u) =>
        withoutOthersInstructions(
          withoutHiddenEmail({ ...u, profilePicture: dpMap.get(u._id) }),
          req.user?.userId,
        ),
      );

      res.status(200).json(enrichedUsers);
    } catch (error) {
      next(error);
    }
  }

  async checkUserExistsByEmail(
    req: AuthenticatedServiceRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      // The lookup is not org-scoped, so the email comes from the token the
      // auth service minted for this one sign-in, never from the request alone.
      // A USER_LOOKUP token minted for a userId carries no email and is refused.
      const tokenEmail = req.tokenPayload?.email;
      const { email } = req.body as { email: string };
      if (
        typeof tokenEmail !== 'string' ||
        tokenEmail.toLowerCase() !== email.toLowerCase()
      ) {
        throw new ForbiddenError(USER_LOOKUP_EMAIL_MISMATCH_MESSAGE);
      }

      const tokenOrgId = req.tokenPayload?.orgId;

      const lookup = (): ReturnType<
        ReturnType<typeof getUserRepository>['listLiveByEmail']
      > =>
        getUserRepository().listLiveByEmail(
          tokenEmail.toLowerCase(),
          USER_LOOKUP_FIELDS.split(' ') as Array<keyof UserDto>,
          tokenOrgId || undefined,
        );
      // a token that names no organisation looks the address up in the install's
      const users = tokenOrgId
        ? await lookup()
        : await inInstallOrg('address-lookup', lookup, []);

      res.json(users);
      return;
    } catch (error) {
      next(error);
    }
  }

  async createUser(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const { userFields, hashedPassword } = await prepareStartingPassword(
        req.body as { email?: string; password?: string },
      );
      const fields = {
        ...userFields,
        role: resolveOptionalUserRole(req.body.role),
      };
      const orgId = req.user?.orgId as string;
      const users = getUserRepository();

      // Refuse a duplicate here rather than letting the unique index throw
      // after side effects have happened. Addresses are stored lowercased.
      const email =
        typeof fields.email === 'string'
          ? fields.email.toLowerCase().trim()
          : '';
      if (email !== '' && (await users.existsLiveEmail(email))) {
        throw userRefusal(
          new BadRequestError('A user with this email already exists'),
          'email_taken',
        );
      }
      // Persist the account and its credential before anything that is hard
      // to take back (the group membership, and the event the graph side
      // acts on). If a later write fails, undo what was saved so the address
      // is free to try again, and nothing has been published.
      // Whether the everyone-group write was reached. A write that threw may
      // still have applied, so the undo takes the membership back either way;
      // before it, there is nothing to take back.
      let groupWriteAttempted = false;
      // True once this request is known to have written the account's credential: the undo discards only that.
      let credentialWritten = false;
      let newUser!: UserDto;
      const rsAvailable = this.config.rsAvailable === 'true';
      // The undo could not safely remove a live account, so it stays: a create
      // that failed, but an account that exists, possibly as an admin.
      const keepAccount = (
        reason: 'admin_now' | 'restored' | 'remove_failed',
        grantStands: boolean,
        error?: unknown,
      ): void => {
        const errorClass =
          error === undefined ? undefined : classifyError(error);
        this.logger[errorClass === undefined ? 'warn' : levelFor(errorClass)](
          'Account kept after a failed create',
          { target_user_id: newUser._id, reason, error_class: errorClass },
        );
        audit('user.create', {
          target: newUser._id,
          targetIsUser: true,
          outcome: 'partial',
          reason: 'kept_after_failure',
        });
        if (grantStands) {
          auditUserChange('user.role.change', newUser._id, 'new_admin');
        }
      };
      const undoSavedAccount = async (reason: string): Promise<void> => {
        // Taking an admin back is a demotion first. Under the admin lock it is
        // refused when another admin was demoted meanwhile on the strength of
        // this one; the conditional removal below then keeps the account.
        let demoted = false;
        if (fields.role === 'admin') {
          try {
            await saveUserEnsuringOrgRetainsAdmin(
              orgId,
              newUser._id,
              { role: 'member' },
              rsAvailable,
            );
            demoted = true;
          } catch (demoteError) {
            const errorClass = classifyError(demoteError);
            this.logger[levelFor(errorClass)](
              'Account could not be made a member before its removal',
              { target_user_id: newUser._id, error_class: errorClass },
            );
          }
        }
        const grantStands = fields.role === 'admin' && !demoted;
        // Only a member goes: the store judges the role at the moment of the
        // write, since the account may have been made an admin since it was
        // saved. Nothing is taken apart before this decides.
        let removed: UserDto | null;
        try {
          removed = await users.markDeleted(newUser.orgId, newUser._id, {
            onlyMember: true,
            undoCreate: true,
          });
        } catch (removeError) {
          // A refused demotion does not make the account an admin: another
          // request may have demoted it already. Read the role back, and
          // record no grant when that read fails too.
          const isAdmin =
            grantStands &&
            (await users
              .getRoleSnapshot(newUser.orgId, newUser._id)
              .then((s) => normalizeUserRole(s?.role) === 'admin')
              .catch(() => false));
          keepAccount('remove_failed', isAdmin, removeError);
          return;
        }
        if (!removed) {
          keepAccount('admin_now', grantStands);
          return;
        }
        // The hard delete decides before anything else is taken apart. False:
        // an invite brought the account back meanwhile (it may have re-added
        // it to the everyone group), or (demo addresses) a sample-account
        // cleanup already deleted it. Either way nothing more is taken.
        try {
          if (
            !(await users.deleteRemoved(newUser.orgId, newUser._id, {
              undoCreate: true,
            }))
          ) {
            keepAccount('restored', false);
            return;
          }
        } catch (cleanupError) {
          this.logger.error(
            `Account was saved but ${reason}, and removing it failed too`,
            {
              userId: newUser._id,
              error:
                cleanupError instanceof Error
                  ? cleanupError.message
                  : String(cleanupError),
            },
          );
          return;
        }
        // Only then what pointed at it (PostgreSQL drops the credential with
        // the row). Each in its own try: when the group write is what failed,
        // this is likely to fail too. A row left behind only names an account
        // that no longer exists, which is better than stripping a live one.
        try {
          if (groupWriteAttempted) {
            await getGroupRepository().removeFromEveryone(
              newUser.orgId,
              newUser._id,
            );
          }
        } catch (membershipError) {
          this.logger.warn(
            `Account was saved but ${reason}, and taking it out of the everyone group failed too`,
            {
              userId: newUser._id,
              error:
                membershipError instanceof Error
                  ? membershipError.message
                  : String(membershipError),
            },
          );
        }
        try {
          if (credentialWritten) {
            await getCredentialRepository().discardForUser(
              newUser._id,
              newUser.email,
            );
          }
        } catch (credentialError) {
          const errorClass = classifyError(credentialError);
          this.logger[levelFor(errorClass)](
            'Account was removed, but discarding its credential failed',
            { target_user_id: newUser._id, error_class: errorClass },
          );
        }
      };

      try {
        newUser = await addWithSeats(1, 'admin', async () => {
          if (isDemoAccountEmail(email)) {
            // A removed sample account that gives up its address can no longer be
            // restored by an invite, so a create the seats or the cap will refuse
            // must not get this far. The locked check at the write stays the one that counts.
            if (fields.role === 'admin') await assertCanPromoteAdmin(orgId);
            await releaseRemovedSampleAddress(email, orgId);
          }
          return fields.role === 'admin'
            ? createUserEnsuringAdminCap(orgId, fields, rsAvailable)
            : users.create(orgId, fields);
        });
      } catch (saveError) {
        // The check above only sees live accounts, but the unique index covers
        // every row, so the email can still collide here: two concurrent
        // creates, or an address held by a soft-deleted account. Either is a
        // refused duplicate, not a server error. Only the email key -- slug is
        // unique too, and a collision there is not a duplicate address.
        if (isDuplicateEmailKeyError(saveError)) {
          throw userRefusal(
            new BadRequestError('A user with this email already exists'),
            'email_taken',
          );
        }
        throw saveError;
      }
      if (hashedPassword !== undefined) {
        try {
          // Only the store's own answer sets it: after a throw nothing is discarded that is not known to be ours.
          credentialWritten =
            (await saveStartingCredential(newUser, hashedPassword, req.ip)) ===
            'created';
          // The account was saved just now, so a password already there is not one this admin chose: answering 201
          // would leave an account that cannot sign in with the password sent.
          if (!credentialWritten) {
            throw new InternalServerError(
              'The starting password could not be stored',
            );
          }
        } catch (credentialError) {
          await undoSavedAccount('its credential was not');
          throw credentialError;
        }
      }

      try {
        groupWriteAttempted = true;
        await getGroupRepository().addToEveryone(newUser.orgId, newUser._id);
      } catch (groupError) {
        await undoSavedAccount('the everyone-group membership was not');
        throw groupError;
      }

      await this.eventService.start();
      const event: Event = {
        eventType: EventType.NewUserEvent,
        timestamp: Date.now(),
        payload: {
          orgId: newUser.orgId,
          userId: newUser._id,
          fullName: newUser.fullName,
          email: newUser.email,
          syncAction: SyncAction.Immediate,
        },
      };
      try {
        await this.eventService.publishEvent(event);
      } catch (publishError) {
        // The event is what the graph side acts on, and publishing writes an
        // outbox row that can fail by itself. Without this undo the address
        // stays taken by an account nothing downstream knows about, a demo
        // account with a password could already sign in, and a retry would hit
        // the unique email index.
        await undoSavedAccount('its creation event was not published');
        throw publishError;
      } finally {
        await this.eventService.stop();
      }
      await getSeatGuard().afterChange();
      auditUserChange(
        'user.create',
        newUser._id,
        hashedPassword !== undefined ? 'demo_password' : undefined,
      );
      if (fields.role === 'admin') {
        auditUserChange('user.role.change', newUser._id, 'new_admin');
      }
      res.status(201).json(newUser);
      void this.inviteCreatedUser(req, newUser, orgId);
    } catch (error) {
      auditUserRefusal('user.create', error);
      next(error);
    }
  }

  /**
   * Generic Just-In-Time user provisioning for OAuth providers (Google, Microsoft, Azure AD, OAuth)
   * Creates user, adds to everyone group, and publishes creation event
   */
  async provisionJitUser(
    email: string,
    userDetails: { firstName?: string; lastName?: string; fullName: string },
    orgId: string,
    provider: 'google' | 'microsoft' | 'azureAd' | 'oauth',
    logger: Logger,
  ) {
    logger.info(`Auto-provisioning user from ${provider}`, { orgId });
    if (await getUserRepository().hasRemovedAccount(orgId, email)) {
      throw new BadRequestError(
        'User account deleted by admin. Please contact your admin to restore your account.',
      );
    }
    const newUser = await addWithSeats(1, 'signIn', () =>
      getUserRepository().create(orgId, {
        email,
        ...userDetails,
        hasLoggedIn: false,
        isDeleted: false,
        role: 'member',
      }),
    );

    // Add to everyone group
    await getGroupRepository().addToEveryone(orgId, newUser._id, {
      liveOnly: true,
    });

    // Publish user creation event
    try {
      await this.eventService.start();
      await this.eventService.publishEvent({
        eventType: EventType.NewUserEvent,
        timestamp: Date.now(),
        payload: {
          orgId: orgId,
          userId: newUser._id,
          fullName: newUser.fullName,
          email: newUser.email,
          syncAction: SyncAction.Immediate,
        },
      });
    } catch (eventError) {
      logger.error('Failed to publish user creation event', {
        error: eventError,
        userId: newUser._id,
      });
    } finally {
      await this.eventService.stop();
    }

    await getSeatGuard().afterChange();
    logger.info(`User auto-provisioned successfully via ${provider}`, {
      userId: newUser._id,
    });

    return newUser;
  }

  /**
   * Extract user details from Google ID token payload
   */
  extractGoogleUserDetails(payload: any, email: string) {
    const firstName = payload?.given_name;
    const lastName = payload?.family_name;
    const displayName = payload?.name;

    const fullName =
      displayName ||
      [firstName, lastName].filter(Boolean).join(' ') ||
      email.split('@')[0];

    return {
      firstName: firstName || undefined,
      lastName: lastName || undefined,
      fullName,
    };
  }

  /**
   * Extract user details from Microsoft/Azure AD decoded token
   */
  extractMicrosoftUserDetails(decodedToken: any, email: string) {
    const firstName = decodedToken?.given_name;
    const lastName = decodedToken?.family_name;
    const displayName = decodedToken?.name;

    const fullName =
      displayName ||
      [firstName, lastName].filter(Boolean).join(' ') ||
      email.split('@')[0];

    return {
      firstName: firstName || undefined,
      lastName: lastName || undefined,
      fullName,
    };
  }

  /**
   * Extract user details from OAuth userInfo response
   */
  extractOAuthUserDetails(userInfo: any, email: string) {
    // Common OAuth/OIDC claims
    const firstName =
      userInfo?.given_name || userInfo?.first_name || userInfo?.firstName;
    const lastName =
      userInfo?.family_name || userInfo?.last_name || userInfo?.lastName;
    const displayName =
      userInfo?.name || userInfo?.displayName || userInfo?.preferred_username;

    const fullName =
      displayName ||
      [firstName, lastName].filter(Boolean).join(' ') ||
      email.split('@')[0];

    return {
      firstName: firstName || undefined,
      lastName: lastName || undefined,
      fullName,
    };
  }

  async updateUser(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      if (!req.user) {
        throw new UnauthorizedError('Unauthorized to update the user');
      }
      let emailChangeRequested = 'notNeeded';

      // Define whitelist of allowed fields that can be updated
      const ALLOWED_UPDATE_FIELDS = [
        'firstName',
        'lastName',
        'fullName',
        'middleName',
        'email',
        'designation',
        'mobile',
        'address',
        'dataCollectionConsent',
        'hasLoggedIn',
        'role',
      ] as const;
      // Fields that change account state rather than profile data; only an org
      // admin may set them, even on their own record.
      const ADMIN_ONLY_FIELDS = ['role', 'hasLoggedIn'] as const;

      // List of sensitive system fields that must never be updated via API
      const RESTRICTED_FIELDS = ['_id', 'orgId', 'slug', '__v'];

      // Check for restricted fields in request body
      const restrictedFieldsFound = RESTRICTED_FIELDS.filter(
        (field) => field in req.body,
      );
      if (restrictedFieldsFound.length > 0) {
        throw new BadRequestError(
          `Cannot update restricted fields: ${restrictedFieldsFound.join(', ')}`,
        );
      }

      // Role and login-state changes require org admin (userAdminOrSelfCheck
      // alone is not enough: it lets a member edit their own record).
      // After userExists, req.user is the target document but still carries JWT userId.
      const sentBody = req.body as Record<string, unknown>;
      // First sign-in marks the user's own record as logged in with the user's
      // own token (userAccount.controller); that one transition stays open, so
      // only an admin can reset someone to "Pending".
      const isSelfMarkedLoggedIn =
        req.params.id === String(req.user.userId) &&
        sentBody.hasLoggedIn === true;
      const adminOnlyFieldsSent = ADMIN_ONLY_FIELDS.filter(
        (field) =>
          field in sentBody &&
          sentBody[field] !== undefined &&
          !(field === 'hasLoggedIn' && isSelfMarkedLoggedIn),
      );
      if (adminOnlyFieldsSent.length > 0) {
        const actorUserId = req.user.userId;
        const requesterIsAdmin =
          !!actorUserId &&
          (await isUserOrgAdmin(
            actorUserId as string,
            req.user.orgId as string,
          ));
        if (!requesterIsAdmin) {
          throw userRefusal(
            new ForbiddenError(
              adminOnlyFieldsSent.includes('role')
                ? 'Only admins can change user roles'
                : 'Only admins can change whether a user has signed in',
            ),
            'not_admin',
          );
        }
      }
      if ('role' in req.body && req.body.role !== undefined) {
        const normalizedRole = normalizeUserRole(req.body.role);
        if (!normalizedRole) {
          throw new BadRequestError('Invalid role. Must be admin or member');
        }
        req.body.role = normalizedRole;
      }

      // Extract only allowed fields from request body
      const updateFields: Partial<
        Record<(typeof ALLOWED_UPDATE_FIELDS)[number], any>
      > = {};
      for (const field of ALLOWED_UPDATE_FIELDS) {
        if (field in req.body && req.body[field] !== undefined) {
          updateFields[field] = req.body[field];
        }
      }

      // If no valid fields to update, return error
      if (Object.keys(updateFields).length === 0) {
        throw new BadRequestError('No valid fields provided for update');
      }

      const { id } = req.params;
      const user = await getUserRepository().getForEdit(
        req.user.orgId as string,
        id as string,
      );

      if (!user) {
        throw new NotFoundError('User not found');
      }
      // Only the owner may change the address. Sending it unchanged, as a client
      // that writes back the whole record does, isn't a change. The route's
      // admin-or-self check has already refused anyone else before the lookup.
      if (
        updateFields.email !== undefined &&
        normalizedEmail(updateFields.email) !== normalizedEmail(user.email)
      ) {
        assertEmailChangeIsSelf(req.user.userId, id);
        assertReservedEmailDomainBelongsToServiceAccount(
          user.kind,
          normalizedEmail(updateFields.email),
        );
      }
      // Before anything is written or mailed; the schema hook is the backstop.
      if (updateFields.role !== undefined) {
        assertServiceAccountRole(user.kind, String(updateFields.role));
      }

      const orgId = req.user.orgId;
      // Unset/legacy role is treated as member so setting role=member is not a change.
      const previousRole = normalizeUserRole(user.role) ?? 'member';
      const roleChanging =
        updateFields.role !== undefined && updateFields.role !== previousRole;
      const demotingAdmin =
        updateFields.role === 'member' &&
        (user.role === 'admin' ||
          (user.role !== 'member' &&
            !!id &&
            !!orgId &&
            (await isUserOrgAdmin(id, orgId))));
      const promotingAdmin =
        updateFields.role === 'admin' && previousRole !== 'admin';
      // The route refuses a token that grants admin; taking admin away only shows here, once
      // the target's current role is known. Sending someone's current role stays open.
      if (req.user.isOAuth === true) {
        if (roleChanging || demotingAdmin) {
          throw new ForbiddenError(SESSION_ONLY_MESSAGE);
        }
        // Not written back, so it cannot undo a promotion made since the read.
        delete updateFields.role;
      }

      if (demotingAdmin && (!id || !orgId)) {
        throw new BadRequestError('User or organization not found');
      }

      // Apply updates only for whitelisted fields
      // Separate email from other fields since it requires special handling (uniqueness check)
      const { email, ...otherUpdateFields } = updateFields;

      // What the account will look like once the other fields are written.
      const pendingUser = { ...user, ...otherUpdateFields };

      // Handle email update separately due to uniqueness check
      if (email !== undefined) {
        // Only update email if it's different from the current email
        const currentEmail = user.email?.toLowerCase().trim();
        const newEmail = email?.toLowerCase().trim();

        if (currentEmail !== newEmail) {
          // Stored addresses are lowercased and the unique index is
          // case-sensitive, so the raw request value can miss an existing
          // lowercase match and the change would only fail later on save.
          await assertEmailFreeForChange(
            req.user.orgId as string,
            newEmail as string,
            id as string,
          );

          const emailSentResponse = await this.emailChange(
            email as string,
            newEmail as string,
            pendingUser,
          );

          if (emailSentResponse.statusCode !== 200) {
            emailChangeRequested = 'failed';
          } else {
            emailChangeRequested = 'sent';
            auditUserChange('user.email_change.request', id as string);
          }
        }
      }

      // Demotion / promotion: RS = Org touch + check + save in one txn
      const rsAvailable = this.config.rsAvailable === 'true';
      let saved: UserDto | null;
      if (demotingAdmin && id && orgId) {
        saved = await saveUserEnsuringOrgRetainsAdmin(
          orgId as string,
          id,
          otherUpdateFields,
          rsAvailable,
        );
      } else if (promotingAdmin && id && orgId) {
        saved = await saveUserEnsuringAdminCap(
          orgId as string,
          id,
          otherUpdateFields,
          rsAvailable,
        );
      } else {
        saved = await getUserRepository().updateProfile(
          orgId as string,
          id as string,
          otherUpdateFields,
        );
      }
      if (!saved) {
        throw new NotFoundError('User not found');
      }
      const updatedUser = saved;
      if (roleChanging) {
        auditUserChange(
          'user.role.change',
          id as string,
          updateFields.role === 'admin' ? 'promote' : 'demote',
        );
      }
      // A user's own first sign-in is told by auth.sign_in, not here.
      const writtenFields = Object.keys(otherUpdateFields).filter(
        (field) =>
          field !== 'role' &&
          !(field === 'hasLoggedIn' && isSelfMarkedLoggedIn),
      );
      if (writtenFields.length > 0) {
        auditUserChange(
          'user.update',
          id as string,
          writtenFields.includes('hasLoggedIn') ? 'sign_in_state' : 'profile',
        );
      }

      // Role change: end this account's sessions, then push force_logout to its connected tabs. Only this
      // organization's: a session elsewhere carries that organization's role, and an admin here has no say there.
      if (roleChanging && id && orgId) {
        const change = {
          subjectId: id,
          previousRole,
          role: String(updateFields.role),
        };
        notifyOwner(USER_ROLE_CHANGED, orgId as string, id, change);
        void notifyConfigChanged(
          USER_ROLE_CHANGED_ADMINS,
          String(orgId),
          req.user.userId as string,
          { ...change, name: updatedUser.fullName?.slice(0, 100) },
        );
      }

      if (roleChanging && id && orgId) {
        try {
          const email = updatedUser.email;
          await getActivityRepository().recordMany([
            {
              orgId: String(orgId),
              userId: id,
              email,
              activityType: userActivitiesType.ROLE_CHANGED,
              ipAddress: req.ip || '',
            },
          ]);

          const notificationService =
            NotificationContainer.getNotificationService();
          notificationService?.emitForceLogout(id, 'role_changed');
        } catch (invalidateError) {
          this.logger.error('Failed to invalidate session after role change', {
            userId: id,
            orgId,
            error:
              invalidateError instanceof Error
                ? invalidateError.message
                : 'Unknown error',
          });
        }
      }

      await this.eventService.start();

      const event: Event = {
        eventType: EventType.UpdateUserEvent,
        timestamp: Date.now(),
        payload: {
          orgId: updatedUser.orgId,
          userId: updatedUser._id,
          fullName: updatedUser.fullName,
          ...(updatedUser.firstName && { firstName: updatedUser.firstName }),
          ...(updatedUser.lastName && { lastName: updatedUser.lastName }),
          ...(updatedUser.designation && {
            designation: updatedUser.designation,
          }),
          email: updatedUser.email,
        } as UserUpdatedEvent,
      };

      await this.eventService.publishEvent(event);
      await this.eventService.stop();
      // Save the updated user
      res.json({
        ...withoutOthersInstructions(updatedUser, req.user?.userId),
        meta: {
          emailChangeMailStatus: emailChangeRequested,
        },
      });
    } catch (error) {
      const who = { target: req.params.id as string, targetIsUser: true };
      auditUserRefusal(
        req.body?.role !== undefined ? 'user.role.change' : 'user.update',
        error,
        who,
      );
      auditUserRefusal('user.email_change.request', error, who);
      next(error);
    }
  }
  async updateFullName(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      if (!req.user) {
        throw new UnauthorizedError('Unauthorized to update the user');
      }

      const { id } = req.params;
      const user = await getUserRepository().updateProfile(
        req.user.orgId as string,
        id as string,
        { fullName: req.body.fullName },
      );

      if (!user) {
        throw new NotFoundError('User not found');
      }
      auditUserChange('user.update', id as string, 'profile');

      await this.eventService.start();
      const event: Event = {
        eventType: EventType.UpdateUserEvent,
        timestamp: Date.now(),
        payload: {
          orgId: user.orgId,
          userId: user._id,
          fullName: user.fullName,
          ...(user.firstName && { firstName: user.firstName }),
          ...(user.lastName && { lastName: user.lastName }),
          ...(user.designation && { designation: user.designation }),
          email: user.email,
        },
      };

      await this.eventService.publishEvent(event);
      await this.eventService.stop();
      res.json(withoutOthersInstructions(user, req.user.userId));
    } catch (error) {
      next(error);
    }
  }

  async updateFirstName(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      if (!req.user) {
        throw new UnauthorizedError('Unauthorized to update the user');
      }

      const { id } = req.params;
      const user = await getUserRepository().updateProfile(
        req.user.orgId as string,
        id as string,
        { firstName: req.body.firstName },
      );

      if (!user) {
        throw new NotFoundError('User not found');
      }
      auditUserChange('user.update', id as string, 'profile');

      await this.eventService.start();
      const event: Event = {
        eventType: EventType.UpdateUserEvent,
        timestamp: Date.now(),
        payload: {
          orgId: user.orgId,
          userId: user._id,
          fullName: user.fullName,
          ...(user.firstName && { firstName: user.firstName }),
          ...(user.lastName && { lastName: user.lastName }),
          ...(user.designation && { designation: user.designation }),
          email: user.email,
        },
      };

      await this.eventService.publishEvent(event);
      await this.eventService.stop();
      res.json(withoutOthersInstructions(user, req.user.userId));
    } catch (error) {
      next(error);
    }
  }

  async updateLastName(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      if (!req.user) {
        throw new UnauthorizedError('Unauthorized to update the user');
      }

      const { id } = req.params;
      const user = await getUserRepository().updateProfile(
        req.user.orgId as string,
        id as string,
        { lastName: req.body.lastName },
      );

      if (!user) {
        throw new NotFoundError('User not found');
      }
      auditUserChange('user.update', id as string, 'profile');

      await this.eventService.start();
      const event: Event = {
        eventType: EventType.UpdateUserEvent,
        timestamp: Date.now(),
        payload: {
          orgId: user.orgId,
          userId: user._id,
          fullName: user.fullName,
          ...(user.firstName && { firstName: user.firstName }),
          ...(user.lastName && { lastName: user.lastName }),
          ...(user.designation && { designation: user.designation }),
          email: user.email,
        },
      };

      await this.eventService.publishEvent(event);
      await this.eventService.stop();
      res.json(withoutOthersInstructions(user, req.user.userId));
    } catch (error) {
      next(error);
    }
  }

  async updateDesignation(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      if (!req.user) {
        throw new UnauthorizedError('Unauthorized to update the user');
      }

      const { id } = req.params;
      const user = await getUserRepository().updateProfile(
        req.user.orgId as string,
        id as string,
        { designation: req.body.designation },
      );

      if (!user) {
        throw new NotFoundError('User not found');
      }
      auditUserChange('user.update', id as string, 'profile');

      await this.eventService.start();
      const event: Event = {
        eventType: EventType.UpdateUserEvent,
        timestamp: Date.now(),
        payload: {
          orgId: user.orgId,
          userId: user._id,
          fullName: user.fullName,
          ...(user.firstName && { firstName: user.firstName }),
          ...(user.lastName && { lastName: user.lastName }),
          ...(user.designation && { designation: user.designation }),
          email: user.email,
        },
      };

      await this.eventService.publishEvent(event);
      await this.eventService.stop();
      res.json(withoutOthersInstructions(user, req.user.userId));
    } catch (error) {
      next(error);
    }
  }

  /** The caller's own screen language; another person's id is refused, whoever asks. */
  async updateLanguage(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      if (!req.user) {
        throw new UnauthorizedError('Unauthorized to update the user');
      }
      const { id } = req.params;
      if (String(req.user.userId).toLowerCase() !== String(id).toLowerCase()) {
        throw new ForbiddenError('You can change only your own language');
      }
      const { language } = req.body as { language: string };
      const user = await getUserRepository().updateProfile(
        req.user.orgId as string,
        id as string,
        { language },
      );
      if (!user) {
        throw new NotFoundError('User not found');
      }
      auditUserChange('user.update', id as string, 'profile');
      res.json({ language: user.language });
    } catch (error) {
      next(error);
    }
  }

  /**
   * The caller's own instructions for the assistant; another person's id is refused, whoever asks. The user event
   * carries them to the graph user, where the chat prompt reads them.
   */
  async updatePersonalInstructions(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      if (!req.user) {
        throw new UnauthorizedError('Unauthorized to update the user');
      }
      const { id } = req.params;
      if (String(req.user.userId).toLowerCase() !== String(id).toLowerCase()) {
        throw new ForbiddenError('You can change only your own instructions');
      }
      const { personalInstructions } = req.body as {
        personalInstructions: string;
      };
      const user = await getUserRepository().updateProfile(
        req.user.orgId as string,
        id as string,
        { personalInstructions },
      );
      if (!user) {
        throw new NotFoundError('User not found');
      }
      auditUserChange('user.update', id as string, 'profile');

      await this.eventService.start();
      await this.eventService.publishEvent({
        eventType: EventType.UpdateUserEvent,
        timestamp: Date.now(),
        payload: {
          orgId: user.orgId,
          userId: user._id,
          fullName: user.fullName,
          ...(user.firstName && { firstName: user.firstName }),
          ...(user.lastName && { lastName: user.lastName }),
          ...(user.middleName && { middleName: user.middleName }),
          ...(user.designation && { designation: user.designation }),
          // Always sent, empty when removed, so the graph user loses them too.
          personalInstructions: user.personalInstructions ?? '',
          email: user.email,
        },
      });
      await this.eventService.stop();
      res.json({ personalInstructions: user.personalInstructions ?? '' });
    } catch (error) {
      next(error);
    }
  }

  async updateEmail(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      if (!req.user) {
        throw new UnauthorizedError('Unauthorized to update the user');
      }

      const { id } = req.params;
      // Same rules as the email branch of updateUser: only the owner may change
      // the address. It is applied by /validateEmailChange once the link sent
      // to the new address is opened — never written here.
      const user = await getUserRepository().getForEdit(
        req.user.orgId as string,
        id as string,
      );

      if (!user) {
        throw new NotFoundError('User not found');
      }
      const body = req.body as { email?: unknown };
      const requested = typeof body.email === 'string' ? body.email : '';
      const newEmail = requested.toLowerCase().trim();
      if (newEmail === '') {
        throw new BadRequestError('email is required');
      }
      if (newEmail === normalizedEmail(user.email)) {
        res.json({ email: user.email, emailChangeMailStatus: 'notNeeded' });
        return;
      }
      assertEmailChangeIsSelf(req.user.userId, id);
      assertReservedEmailDomainBelongsToServiceAccount(user.kind, newEmail);
      await assertEmailFreeForChange(
        req.user.orgId as string,
        newEmail,
        id as string,
      );
      const emailSentResponse = await this.emailChange(
        requested,
        newEmail,
        user,
      );
      if (emailSentResponse.statusCode !== 200) {
        throw mailFailureError(
          emailSentResponse,
          'send the verification email to the new address',
        );
      }
      auditUserChange('user.email_change.request', id as string);
      res.json({ email: user.email, emailChangeMailStatus: 'sent' });
    } catch (error) {
      auditUserRefusal('user.email_change.request', error, {
        target: req.params.id as string,
        targetIsUser: true,
      });
      next(error);
    }
  }

  /**
   * Removes the account (`remove`; null when it is no longer a live member) once the person's own access to project files
   * has ended. When the account stays, they get back what this request took; a person another delete removed gets
   * nothing back.
   */
  protected async withProjectAccessRevoked(
    orgId: string,
    userId: string,
    remove: () => Promise<UserDto | null>,
  ): Promise<UserDto> {
    let taken: TakenAccess[] | undefined;
    try {
      taken = await ProjectFileAccessService.endForRemoval(
        this.config,
        orgId,
        userId,
      );
      const removed = await remove();
      if (removed) return removed;
      if (await this.isGone(orgId, userId))
        throw new NotFoundError('User not found');
      throw userRefusal(
        new BadRequestError(USER_PROMOTED_DURING_DELETE),
        'not_member',
      );
    } catch (error) {
      // Our own token was refused: nothing was taken, and nothing can be given back.
      if (taken === undefined && error instanceof BadGatewayError) throw error;
      const { config } = this;
      if (
        !(await ProjectFileAccessService.giveBack(config, orgId, userId, taken))
      )
        throw markClientSafe(
          withCause(new ServiceUnavailableError(USER_DELETE_STOPPED), error),
        );
      throw error;
    }
  }

  /** Ends the sessions and links from before the removal, also if the account later comes back. */
  protected async recordRemoval(
    { orgId, _id: userId, email }: UserDto,
    ip: string | undefined,
    tx?: Tx,
  ): Promise<void> {
    try {
      await getActivityRepository().record(
        {
          orgId,
          userId,
          email,
          activityType: userActivitiesType.ACCOUNT_DELETED,
          ipAddress: ip ?? '',
        },
        tx,
      );
    } catch (error) {
      // As it is, for the transaction: it may be one to try again.
      if (tx) throw error;
      throw markClientSafe(
        withCause(new ServiceUnavailableError(USER_DELETE_NOT_RECORDED), error),
      );
    }
  }

  private async isGone(orgId: string, userId: string): Promise<boolean> {
    return (await getUserRepository().getAny(orgId, userId))?.isDeleted ?? true;
  }

  /**
   * Everything a delete does once the account is removed: first what ends the person's ways in, then what cannot be
   * undone. `user` is the account as the removal stored it. Returns the edition's fields for the answer.
   */
  protected async finishRemoval(
    req: AuthenticatedUserRequest,
    user: UserDto,
    more: RemovalStep[] = [],
  ): Promise<Record<string, unknown>> {
    const { orgId, _id: userId, email, purge } = user;
    // Looked at again by each step that hands something over: an admin demoted or removed since takes nothing more, and
    // when it can't be read that step fails.
    let account = user;
    const activeHeir = async (): Promise<string | null> => {
      account = await withActiveHeir(
        { ...account, deletedAt: user.deletedAt },
        this.config.rsAvailable === 'true',
      );
      return account.purge?.heirUserId ?? null;
    };
    let fields: Record<string, unknown> = {};
    let allPlanned = false;
    await runRemovalSteps(user, [
      ['access', () => revokeUserAccess(orgId, userId)],
      ['engineSignIns', () => this.engineSignIns?.eraseUser(orgId, userId)],
      ...more,
      // Before the heir is looked at again: another one takes these over with the rest.
      [
        'projectsLeft',
        async () => {
          account = await withProjectsLeft(account);
          allPlanned = true;
        },
      ],
      ['apps', async () => handOverUserApps(orgId, userId, await activeHeir())],
      [
        'projects',
        async () => {
          // None moves without the others: with one left, a repeated delete could take them back from an heir who has
          // their chats by then.
          if (!allPlanned)
            throw new InternalServerError('The projects left are not known');
          await activeHeir();
          await handOverProjects(account, this.config.rsAvailable === 'true');
          await passOnWithProjects(user, this.principalDeletion);
        },
      ],
      [
        'dashboards',
        async () => {
          await activeHeir();
          await handOverDashboards(account, this.config.rsAvailable === 'true');
        },
      ],
      ['groups', () => leaveGroups(user, this.config.rsAvailable === 'true')],
      ['instances', () => this.personalInstances?.eraseUser(orgId, userId)],
      ['modelAccounts', () => this.modelAccounts?.eraseUser(orgId, userId)],
      ['schedules', () => this.schedules?.eraseUser(orgId, userId)],
      ['memories', () => this.memories?.eraseUser(orgId, userId)],
      // What stores this build does not know of keep for them (`DataEraserExtension`).
      ['extension', () => this.extension?.eraseUser(orgId, userId)],
      ['inbox', () => this.inbox?.eraseUser(orgId, userId)],
      [
        'slack',
        () => getSlackUserLinkRepository().removeForUser(orgId, userId),
      ],
      [
        'chats',
        async () => {
          fields = await conversationExtensions().lifecycle.userDeleted(
            orgId,
            userId,
            {
              actorUserId: String(req.user?.userId ?? req.user?._id),
              requestId: req.context?.requestId,
              logger: this.logger,
            },
          );
        },
      ],
      // Again: another delete that stopped may have given it back just before the removal.
      [
        'members',
        async () => {
          const { config } = this;
          let taken: TakenAccess[] | undefined;
          try {
            taken = await ProjectFileAccessService.endForRemoval(
              config,
              orgId,
              userId,
            );
            await leaveProjects(user, this.config.rsAvailable === 'true');
          } catch (error) {
            // Only for a person restored meanwhile: their memberships stay, and so does their access to the files.
            const back = await ProjectFileAccessService.giveBack(
              config,
              orgId,
              userId,
              taken,
            );
            // Not only a restore: the admin has to look at what they can use.
            if (!back)
              throw withCause(new Error('Project access not back'), error);
            throw error;
          }
        },
      ],
      ['password', () => clearEarlierPassword(user)],
      ['seats', () => getSeatGuard().afterChange()],
      [
        'event',
        async () => {
          const heirUserId = await activeHeir();
          // The files of the projects go where the projects went, or a restore would not find them.
          const now = await getUserRepository().getAny(orgId, userId);
          const projects = await projectCollections(orgId, now?.purge);
          await this.eventService.start();
          await this.eventService.publishEvent(
            userDeletedEvent({ orgId, _id: userId, email }, 'delete', {
              heirUserId,
              ...projects,
              ...(purge?.deleteData ? { deleteData: true } : {}),
              deletedAt: new Date(user.deletedAt ?? Date.now()).getTime(),
            }),
          );
          await this.eventService.stop();
        },
      ],
    ]);
    return fields;
  }

  async deleteUser(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      if (!req.user) {
        throw new UnauthorizedError('Unauthorized to delete the user');
      }
      const { id } = req.params;

      const user = await getUserRepository().getAny(
        req.user.orgId as string,
        id as string,
      );

      if (!user) {
        throw new NotFoundError('User not found');
      }

      const userId = user?._id;
      const orgId = user?.orgId;
      if (!userId || !orgId) {
        throw new NotFoundError('Account not found');
      }

      if (user.isDeleted) {
        if (!removedByDelete(user)) throw new NotFoundError('User not found');
        const fields = await this.finishRemoval(req, user);
        res.json({ message: 'User deleted successfully', ...fields });
        return;
      }
      // Restored since this request found them removed: it asked to finish a delete, not for a new one.
      if (req.user.isDeleted) throw new NotFoundError('User not found');

      // Fail closed: only explicit members may be deleted (unset/legacy ≠ deletable).
      if (user.role !== 'member') {
        throw userRefusal(
          new BadRequestError(
            'User cannot be deleted. Please demote the user from admin first.',
          ),
          'not_member',
        );
      }

      const actorIdRaw: unknown = req.user.userId ?? req.user._id;
      if (actorIdRaw == null) {
        throw new UnauthorizedError('Unauthorized to delete the user');
      }
      // The admin's choice: what only the person reaches is deleted at the purge instead of handed over to them.
      const deleteData = req.query.deleteData === 'true';

      // CLEANUP-G2: with no admin to take their shared conversations nothing is deleted; checked first, writing nothing.
      // Only where a delete erases for the org (ADR-OPS-08): otherwise the conversations stay.
      const chatHandOver = (await erasureOnDelete(orgId))
        ? this.principalDeletion
        : null;
      await chatHandOver?.assertHandOverPossible(orgId, userId);

      // With the connectors service down the delete fails here, and nothing has changed.
      await this.personalInstances?.assertAnswers?.();

      // Restored before and not everything came back: that is finished first, or it would stay with the earlier heir.
      if (user.purge?.restoredAt !== undefined) {
        const failure = await this.finishRestore(orgId, user);
        if (failure) throw failure;
      }

      // Only while still a member: someone promoted since the check above may be
      // the admin a concurrent demotion counted on, and removing them could
      // leave the organisation with none.
      // Only while still live, too: of two deletes at once one removes the account and announces it; the other
      // answers not found.
      const removal = {
        signedOut: true,
        deletedBy: req.user?.userId ?? req.user?._id,
        onlyMember: true,
        onlyLive: true,
        ...(await planHandOver(orgId, userId, {
          actorUserId: idOf(actorIdRaw),
          deleteData,
        })),
        deleteData,
      };
      // CLEANUP-G2: their private conversations go and the shared ones move to an admin in the transaction that removes
      // the account, so a delete that stops, or finds them made an admin meanwhile, leaves them both.
      // In that transaction too, or a removed account could come back without it. Without transactions it comes first: a
      // removal that then fails has only signed the person out.
      const record = (tx?: Tx): Promise<void> =>
        this.recordRemoval(user, req.ip, tx);
      const atomic = unitsAreAtomic(this.config.rsAvailable === 'true');
      const removed = await this.withProjectAccessRevoked(
        orgId,
        userId,
        async () => {
          if (!atomic) await record();
          return chatHandOver
            ? chatHandOver.handOverUser(
                orgId,
                userId,
                idOf(actorIdRaw),
                removal,
                atomic ? record : undefined,
              )
            : createUnitOfWork(this.config.rsAvailable === 'true').run(
                async (tx) => {
                  const gone = await getUserRepository().markDeleted(
                    orgId,
                    userId,
                    removal,
                    tx,
                  );
                  if (gone && atomic) await record(tx);
                  return gone;
                },
              );
        },
      );
      auditUserChange('user.delete', userId);
      emitPlatformEvent('user.removed', { orgId, userId });
      void notify(USER_REMOVED, {
        orgId,
        recipientUserIds: [userId],
        data: { userId, bucket: minuteBucket() },
        mailData: { toEmail: removed.email || user.email },
      });
      const fields = await this.finishRemoval(req, removed);
      res.json({ message: 'User deleted successfully', ...fields });
    } catch (error) {
      auditUserRefusal('user.delete', error, {
        target: req.params.id as string,
        targetIsUser: true,
      });
      next(error);
    }
  }

  async updateUserDisplayPicture(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const upload = readImageUpload(req.body as unknown);
      const orgId = req.user?.orgId;
      const userId = req.user?.userId;

      if (upload === undefined) {
        throw new BadRequestError('DP File is required');
      }
      const dpBuffer = upload.buffer;
      assertRasterImage(
        dpBuffer,
        ['png', 'jpeg', 'webp', 'gif'],
        'Profile photo must be a PNG, JPEG, WebP or GIF image',
      );
      // Turned as the camera says, and on white: JPEG has no transparency and would make it black.
      const encode = (quality: number): Promise<Buffer> =>
        decodeUploadedImage(() =>
          sharp(dpBuffer)
            .rotate()
            .flatten({ background: '#fff' })
            .jpeg({ quality })
            .toBuffer(),
        );
      let quality = 100;
      let compressedImageBuffer = await encode(quality);
      while (compressedImageBuffer.length > 100 * 1024 && quality > 10) {
        quality -= 10;
        compressedImageBuffer = await encode(quality);
      }

      if (compressedImageBuffer.length > 100 * 1024) {
        throw new LargePayloadError('File too large , limit:1MB');
      }
      const compressedPic = compressedImageBuffer.toString('base64');
      const compressedPicMimeType = 'image/jpeg';

      await getPictureRepository().set(
        orgId as string,
        userId as string,
        compressedPic,
        compressedPicMimeType,
      );
      res.setHeader('Content-Type', compressedPicMimeType);
      res.status(201).send(compressedImageBuffer);
      return;
    } catch (error) {
      next(error);
    }
  }

  async getUserDisplayPicture(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = req.user?.orgId;
      const userId = req.user?.userId;

      const userDp = await getPictureRepository().get(
        orgId as string,
        userId as string,
      );
      if (!userDp?.pic) {
        res.status(200).json({ errorMessage: 'User pic not found' });
        return;
      }

      const userDisplayBuffer = Buffer.from(userDp.pic, 'base64');
      if (userDp.mimeType) {
        res.setHeader('Content-Type', userDp.mimeType);
      }
      res.status(200).send(userDisplayBuffer);
      return;
    } catch (error) {
      next(error);
    }
  }

  async removeUserDisplayPicture(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = req.user?.orgId;
      const userId = req.user?.userId;

      const userDp = await getPictureRepository().remove(
        orgId as string,
        userId as string,
      );

      if (!userDp) {
        res
          .status(200)
          .json({ errorMessage: 'User display picture not found' });
        return;
      }

      res.status(200).send(userDp);
    } catch (error) {
      next(error);
    }
  }

  async resendInvite(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const { id } = req.params;
      if (!id) {
        throw new BadRequestError('Id is required');
      }

      if (!req.user) {
        throw new NotFoundError('User not found');
      }
      const orgId = req.user.orgId;
      const org = await getOrgRepository().getLive(orgId as string);
      const user = await getUserRepository().getForEdit(orgId, id);
      if (!user) {
        throw new NotFoundError('User not found');
      }
      if (user?.hasLoggedIn) {
        throw new BadRequestError('User has already accepted the invite');
      }
      if (user.kind === 'service') {
        throw new BadRequestError('A service account cannot be invited');
      }
      if (user.isDisabled) {
        throw new BadRequestError(
          'This account is deactivated. Reactivate it before you send the invite again.',
        );
      }
      if (user.purge?.restoredAt !== undefined) {
        const failure = await this.finishRestore(orgId as string, user);
        if (failure) throw failure;
      }

      const email = user?.email;
      const inviter = req.user?.fullName as string | undefined;
      const userId = req.user?.userId;
      const authToken = fetchConfigJwtGenerator(
        userId as string,
        orgId as string,
        this.config.scopedJwtSecret,
      );
      let result = await this.authService.passwordMethodEnabled(authToken);

      if (result.statusCode !== 200) {
        throw new InternalServerError('Error fetching auth methods');
      }
      if (result.data?.isPasswordAuthEnabled) {
        const { passwordResetToken, mailAuthToken } =
          jwtGeneratorForNewAccountPassword(
            email,
            id,
            orgId as string,
            this.config.scopedJwtSecret,
          );

        result = await this.mailService.sendMail({
          emailTemplateType: 'appuserInvite',
          initiator: {
            jwtAuthToken: mailAuthToken,
            orgId: orgId?.toString(),
          },
          usersMails: [email],
          subject: `You are invited to join ${org?.registeredName} `,
          templateData: {
            invitee: inviter,
            orgName: org?.shortName || org?.registeredName,
            link: `${this.config.frontendUrl}/reset-password#token=${passwordResetToken}`,
          },
        });
        if (result.statusCode !== 200) {
          throw mailFailureError(result, 'send the invitation');
        }
      } else {
        result = await this.mailService.sendMail({
          emailTemplateType: 'appuserInvite',
          initiator: {
            jwtAuthToken: mailJwtGenerator(email, this.config.scopedJwtSecret),
            orgId: orgId?.toString(),
          },
          usersMails: [email],
          subject: `You are invited to join ${org?.registeredName} `,
          templateData: {
            invitee: inviter,
            orgName: org?.shortName || org?.registeredName,
            link: `${this.config.frontendUrl}/sign-in`,
          },
        });
        if (result.statusCode !== 200) {
          throw mailFailureError(result, 'send the invitation');
        }
      }

      auditUserChange('user.invite', id, 'resend');
      emitPlatformEvent('user.invited', { orgId: String(orgId), userId: id });
      res.status(200).json({ message: 'Invite sent successfully' });
      return;
    } catch (error) {
      next(error);
    }
  }

  /**
   * Members may invite only as member and may not attach groupIds.
   * Admin role / group assignment stay org-admin only.
   */
  protected async assertMemberInviteConstraints(
    actorUserId: string | undefined,
    orgId: string | undefined,
    inviteRole: 'admin' | 'member',
    groupIds?: unknown,
  ): Promise<void> {
    const wantsAdminRole = inviteRole === 'admin';
    const wantsGroups = Array.isArray(groupIds) && groupIds.length > 0;
    if (!wantsAdminRole && !wantsGroups) {
      return;
    }

    const actorIsAdmin =
      !!actorUserId && !!orgId && (await isUserOrgAdmin(actorUserId, orgId));
    if (actorIsAdmin) {
      return;
    }
    if (wantsAdminRole) {
      throw userRefusal(
        new ForbiddenError('Members can only invite users as member'),
        'not_admin',
      );
    }
    throw userRefusal(
      new ForbiddenError('Members cannot assign groups when inviting'),
      'not_admin',
    );
  }

  async addManyUsers(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const { emails, groupIds, role } = req.body;

      if (!req.user) {
        throw new NotFoundError('User not found');
      }
      if (!emails) {
        throw new BadRequestError('emails are required');
      }
      if (!Array.isArray(emails)) {
        throw new BadRequestError('Please provide an array of email addresses');
      }

      const invalid = (emails as unknown[]).flatMap((email, i) =>
        isValidEmail(email) ? [] : [i + 1],
      );
      if (invalid.length > 0) {
        const more = invalid.length - 10;
        throw new BadRequestError(
          `Invalid emails are found: number ${invalid.slice(0, 10).join(', ')}${more > 0 ? ` and ${String(more)} more` : ''} in the list`,
        );
      }
      this.refuseServiceAccountAddresses(
        this.normalizeEmails(emails as string[]),
      );

      // role is validated by bulkInviteValidationSchema when present
      const inviteRole = role === 'admin' ? 'admin' : 'member';
      await this.assertMemberInviteConstraints(
        req.user.userId as string,
        req.user.orgId as string,
        inviteRole,
        groupIds,
      );

      const orgId = req.user.orgId;
      const org = await getOrgRepository().getLive(orgId as string);
      const normalizedEmails = this.normalizeEmails(emails);

      await this.eventService.start();
      // Deliberately not calling eventService.stop(): the MessageProducer is a
      // shared singleton (connected at startup, disconnected in the container's
      // dispose()). Stopping it here would drop the connection for concurrent
      // requests and for the background task in addManyUsersFromFile.
      const result = await this.processInvites(
        normalizedEmails,
        groupIds,
        orgId as string,
        req.user?.fullName,
        org,
        inviteRole,
        String(req.user.userId),
        () => isUserOrgAdmin(String(req.user?.userId), String(orgId)),
      );

      if (
        result.invited === 0 &&
        result.restored === 0 &&
        result.reinvited === 0
      ) {
        if (result.notRestored.length > 0)
          throw markClientSafe(new ServiceUnavailableError(USERS_NOT_RESTORED));
        if (result.refusedReason !== undefined) {
          throw new ForbiddenError(result.refusedReason);
        }
        throw new ConflictError(
          'All provided emails already have active accounts',
        );
      }

      if (result.mailFailed.length > 0) {
        const failure = mailFailureError(
          { statusCode: result.mailErrorCode ?? 500, data: undefined },
          'send the invitations',
        );
        // A count, never the addresses: this message is logged.
        if (result.refusedReason !== undefined)
          failure.message += ` Not added: ${String(result.refused.length)}. ${result.refusedReason}`;
        if (result.notRestored.length > 0)
          failure.message += ` Not brought back yet: ${String(result.notRestored.length)}. Please invite them again.`;
        throw failure;
      }

      res.status(200).json({
        message:
          'Invites queued. Emails are being sent in the background and may take a few minutes.',
        queued: true,
        invited: result.invited,
        reinvited: result.reinvited,
        restored: result.restored,
        alreadyActive: result.alreadyActive,
        refused: result.refused,
        refusedReason: result.refusedReason,
        notRestored: result.notRestored,
      });
    } catch (error) {
      auditUserRefusal('user.invite', error);
      next(error);
    }
  }

  /**
   * The organisation an invite check looks in. The caller's own by default;
   * a subclass that lets an administrator act for another organisation
   * overrides this.
   */
  // eslint-disable-next-line @typescript-eslint/require-await -- async so an override can await
  protected async resolveInviteCheckOrgId(
    _req: AuthenticatedUserRequest,
  ): Promise<string> {
    return currentOrgContext().orgId as string;
  }

  /**
   * Says which of the given addresses already have an account in this
   * organisation, removed ones included (an invite brings those back), so the
   * invite form can warn before anything is sent. Addresses that would get a
   * new account are left out of the answer. Removed accounts are named to an
   * administrator only. Sends nothing and changes nothing.
   */
  async checkInviteStatus(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      if (!req.user) {
        throw new NotFoundError('User not found');
      }
      const { emails } = (req.body ?? {}) as { emails?: unknown };
      if (!Array.isArray(emails)) {
        throw new BadRequestError('Please provide an array of email addresses');
      }
      if (emails.length > MAX_BULK_INVITE) {
        throw new BadRequestError(
          `At most ${MAX_BULK_INVITE} addresses can be checked at once`,
        );
      }
      const orgId = await this.resolveInviteCheckOrgId(req);
      // Asked whatever is found, so the time an answer takes says nothing about an address.
      const seesRemoved = await isUserOrgAdmin(
        String(req.user.userId),
        String(currentOrgContext().orgId),
      );
      const candidates = this.normalizeEmails(
        emails.filter((email): email is string => typeof email === 'string'),
      ).filter((email) => isValidEmail(email) && !isServiceAccountEmail(email));

      const existing =
        candidates.length === 0
          ? []
          : (await getUserRepository().listByEmails(orgId, candidates)).filter(
              // A service account is not a person, so it is not "already here".
              (user) =>
                user.kind !== 'service' && (!user.isDeleted || seesRemoved),
            );

      res.status(200).json({
        existing: existing.map((user) => ({
          email: user.email,
          status: inviteAddressStatus(user),
        })),
      });
    } catch (error) {
      next(error);
    }
  }

  async addManyUsersFromFile(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      if (!req.user) {
        throw new NotFoundError('User not found');
      }

      const file = req.body.fileBuffer as FileBufferInfo | undefined;
      if (!file) {
        throw new BadRequestError('No file uploaded');
      }

      let parsedEmails: string[];
      try {
        parsedEmails = this.parseEmailsFromFile(file.buffer);
      } catch {
        throw new BadRequestError(
          'Could not read the file. Upload a valid CSV or Excel file.',
        );
      }

      const normalizedEmails = this.normalizeEmails(parsedEmails);
      if (normalizedEmails.length === 0) {
        throw new BadRequestError('No email addresses found in the file');
      }
      if (normalizedEmails.length > MAX_BULK_INVITE) {
        throw new BadRequestError(
          `File exceeds the ${MAX_BULK_INVITE}-user limit`,
        );
      }

      const groupIds = this.uploadedGroupIds(req.body.groupIds);

      await this.assertMemberInviteConstraints(
        req.user.userId as string,
        req.user.orgId as string,
        'member',
        groupIds,
      );

      const orgId = req.user.orgId;
      const inviterUserId = req.user?.userId;
      const inviterName = req.user?.fullName;
      const org = await getOrgRepository().getLive(orgId as string);

      const validEmails = normalizedEmails.filter((email) =>
        isValidEmail(email),
      );
      const invalidEmails = normalizedEmails.filter(
        (email) => !isValidEmail(email),
      );

      res.status(202).json({
        message: 'Import started. You will be notified when it finishes.',
      });

      setImmediate(async () => {
        // ponytail: in-process fire-and-forget — a crash mid-batch loses the
        // remaining invites. Move behind a broker consumer if durability matters.
        try {
          await this.eventService.start();
          const result = await this.processInvites(
            validEmails,
            groupIds,
            orgId as string,
            inviterName,
            org,
            'member',
            String(inviterUserId),
            () => isUserOrgAdmin(String(inviterUserId), String(orgId)),
          );
          await this.notifyInviteResult(inviterUserId, orgId, {
            ...result,
            invalid: invalidEmails,
          });
          // Deliberately not calling eventService.stop(): the MessageProducer is
          // a shared singleton (connected at startup, disconnected in the
          // container's dispose()). Stopping it here would drop the connection
          // for concurrent requests and the notification producer.
        } catch (error) {
          this.logger.error('Bulk invite from file failed', { error });
          await this.notifyInviteFailure(inviterUserId, orgId);
        }
      });
    } catch (error) {
      auditUserRefusal('user.invite', error);
      next(error);
    }
  }

  /**
   * Refuses the whole batch before anything is written; the message names no
   * address, as client messages here never do. The user schema refuses them too, but only at the save, by which
   * time the other addresses in the batch may already be stored.
   */
  protected refuseServiceAccountAddresses(emails: readonly string[]): void {
    const reserved = emails.filter((email) => isServiceAccountEmail(email));
    if (reserved.length > 0) {
      throw new BadRequestError(
        'Addresses reserved for service accounts cannot be invited.',
      );
    }
  }

  protected normalizeEmails(emails: string[]): string[] {
    const seen = new Set<string>();
    const result: string[] = [];
    for (const raw of emails) {
      if (raw == null) continue;
      const email = String(raw)
        .trim()
        .replace(/^\uFEFF/, '')
        .toLowerCase();
      if (email && !seen.has(email)) {
        seen.add(email);
        result.push(email);
      }
    }
    return result;
  }

  /** The mail of a resent invitation, by its address, so that it shares the limit of a first one. */
  async inviteMailOfUser(req: AuthenticatedUserRequest): Promise<InviteMail> {
    const user = await this.userToInviteAgain(req);
    // Nobody to mail: the handler says why.
    return user?.email ? { count: 1, to: [user.email] } : NO_INVITE_MAIL;
  }

  protected async userToInviteAgain(
    req: AuthenticatedUserRequest,
  ): Promise<{ email?: string } | null> {
    const { id } = req.params;
    return id && req.user
      ? await getUserRepository().getForEdit(
          String(currentOrgContext().orgId),
          id,
        )
      : null;
  }

  /** What a list of addresses would mail, for the limit on invitations. A list the handler refuses mails nobody. */
  async inviteMailOfList(req: AuthenticatedUserRequest): Promise<InviteMail> {
    const { emails, groupIds, role } = req.body as {
      emails: string[];
      groupIds?: string[];
      role?: string;
    };
    if (
      emails.some(
        (email) => !isValidEmail(email) || isServiceAccountEmail(email),
      )
    )
      return NO_INVITE_MAIL;
    return this.inviteMailTo(
      req,
      this.normalizeEmails(emails),
      role === 'admin' ? 'admin' : 'member',
      groupIds,
    );
  }

  /** What an uploaded list would mail, for the limit on invitations. An unreadable file mails nobody; the import says so. */
  async inviteMailOfFile(req: AuthenticatedUserRequest): Promise<InviteMail> {
    const { fileBuffer, groupIds } = req.body as {
      fileBuffer?: FileBufferInfo;
      groupIds?: unknown;
    };
    let to: string[];
    let groups: string[] | undefined;
    try {
      to = fileBuffer
        ? this.normalizeEmails(this.parseEmailsFromFile(fileBuffer.buffer))
        : [];
      groups = this.uploadedGroupIds(groupIds);
    } catch {
      return NO_INVITE_MAIL;
    }
    // Longer lists are refused by the import.
    if (to.length > MAX_BULK_INVITE) return NO_INVITE_MAIL;
    return this.inviteMailTo(
      req,
      to.filter((email) => isValidEmail(email)),
      'member',
      groups,
    );
  }

  /** The addresses of *emails* an invitation mails: nobody when the caller may not send it, and not who signed in already. */
  private async inviteMailTo(
    req: AuthenticatedUserRequest,
    emails: string[],
    role: 'admin' | 'member',
    groupIds: string[] | undefined,
  ): Promise<InviteMail> {
    const { userId, orgId } = req.user as { userId: string; orgId: string };
    try {
      await this.assertMemberInviteConstraints(userId, orgId, role, groupIds);
    } catch (error) {
      if (error instanceof ForbiddenError) return NO_INVITE_MAIL;
      throw error;
    }
    const invitable = emails.filter((email) => !isServiceAccountEmail(email));
    if (invitable.length === 0) return NO_INVITE_MAIL;
    const signedIn = new Set(
      (await getUserRepository().listByEmails(orgId, invitable))
        .filter((user) => !user.isDeleted && user.hasLoggedIn)
        .map((user) => user.email),
    );
    const to = invitable.filter((email) => !signedIn.has(email));
    return { count: to.length, to };
  }

  /** The group ids of an upload's form, where they are a JSON array; throws the refusal of the import. */
  private uploadedGroupIds(field: unknown): string[] | undefined {
    let groupIds: string[] | undefined;
    if (typeof field === 'string' && field) {
      let parsed: unknown;
      try {
        parsed = JSON.parse(field);
      } catch {
        parsed = undefined;
      }
      if (!Array.isArray(parsed)) {
        throw new BadRequestError(
          'groupIds must be a JSON array of group ids, such as ["<id>"]',
        );
      }
      groupIds = parsed as string[];
    } else if (Array.isArray(field)) {
      groupIds = field as string[];
    }
    // Reject invalid ids on the request thread — otherwise Mongo throws a
    // CastError deep in the background task, surfacing only as a generic
    // failure notification.
    if (groupIds?.some((id) => !isValidId(id))) {
      throw new BadRequestError(
        'groupIds must contain valid MongoDB ObjectIds',
      );
    }
    return groupIds;
  }

  protected parseEmailsFromFile(buffer: Buffer): string[] {
    // Excel exports UTF-8 CSVs with a leading BOM; strip it so it never leaks
    // into the first cell, and force UTF-8 so non-ASCII text isn't mis-decoded.
    let input = buffer;
    if (
      input.length >= 3 &&
      input[0] === 0xef &&
      input[1] === 0xbb &&
      input[2] === 0xbf
    ) {
      input = input.subarray(3);
    }
    // Cap rows read so a small but densely-packed upload can't inflate into a
    // huge sheet and block the event loop; the MAX_BULK_INVITE check runs later
    // on the extracted emails, so a header row + the limit is enough headroom.
    const workbook = XLSX.read(input, {
      type: 'buffer',
      codepage: 65001,
      sheetRows: MAX_BULK_INVITE + 5,
    });
    const emails: string[] = [];
    for (const sheetName of workbook.SheetNames) {
      const sheet = workbook.Sheets[sheetName];
      if (!sheet) continue;
      const rows = XLSX.utils.sheet_to_json<unknown[]>(sheet, {
        header: 1,
        blankrows: false,
      });
      for (const row of rows) {
        for (const cell of row) {
          if (cell == null) continue;
          const value = String(cell).trim();
          // 254 = max email length per RFC 5321; skip longer cells so a huge
          // malformed value never bloats the parsed/invalid list.
          if (value.length <= 254 && value.includes('@')) {
            emails.push(value);
          }
        }
      }
    }
    return emails;
  }

  protected async processInvites(
    emails: string[],
    groupIds: string[] | undefined,
    orgId: string,
    inviterName: string | undefined,
    org: { registeredName?: string; shortName?: string } | null,
    inviteRole: 'admin' | 'member' = 'member',
    /** Who sends the invite. */
    _inviterUserId?: string,
    /** Whether an admin asks: only then do removed people come back, and does a refusal speak of adding seats. */
    mayRestore: () => Promise<boolean> = () => Promise.resolve(false),
  ): Promise<InviteResult> {
    for (let retries = 3; ; retries--) {
      try {
        return await this.inviteOnce(
          emails,
          groupIds,
          orgId,
          inviterName,
          org,
          inviteRole,
          mayRestore,
        );
      } catch (error) {
        // Somebody else invited one of these addresses meanwhile: read the list again, it is a pending account now.
        // Or took seats this list was counting on: the next pass refuses the addresses that no longer fit.
        if (
          retries === 0 ||
          !(
            error instanceof UniqueConstraintError ||
            error instanceof SeatsFullError
          )
        ) {
          throw error;
        }
      }
    }
  }

  private async inviteOnce(
    emails: string[],
    groupIds: string[] | undefined,
    orgId: string,
    inviterName: string | undefined,
    org: { registeredName?: string; shortName?: string } | null,
    inviteRole: 'admin' | 'member',
    mayRestore: () => Promise<boolean>,
  ): Promise<InviteResult> {
    // Service-account addresses are not invitable, and are dropped before
    // anything is derived from the list. They belong to machine identities
    // managed on their own screen: inviting one would try to send mail to a
    // domain that does not resolve, and a deleted one would be restored as a
    // person — which would also let an invite occupy a name the service
    // account screen then could not use. They must not count toward the
    // administrator limit either.
    emails = emails.filter((email) => !isServiceAccountEmail(email));

    const users = getUserRepository();
    const groups = getGroupRepository();
    const hasGroups = groupIds !== undefined && groupIds.length > 0;
    // addMemberToGroups writes deleted groups too, so they count as found.
    const foundGroups = hasGroups
      ? await foundGroupIds(groupIds, (id) => groups.get(orgId, id))
      : new Set<string>();
    const readAt = Date.now();
    let found = (await users.listByEmails(orgId, emails)).filter(
      (user) => user.kind !== 'service',
    );
    // Left out here, before anything of theirs is ended or written.
    let needAdmin = found
      .filter((user) => user.isDeleted)
      .map((user) => user.email);
    if (needAdmin.length > 0 && (await mayRestore())) needAdmin = [];
    emails = emails.filter((email) => !needAdmin.includes(email));
    found = found.filter((user) => !needAdmin.includes(user.email));
    // Restoring counts as adding. In the order given, those without a live
    // account get a seat while the licence has room; the rest are refused
    // whole, before anything is written for them.
    const live = new Set(
      found.filter((user) => !user.isDeleted).map((user) => user.email),
    );
    const seats = await getSeatGuard().check();
    const refused = emails
      .filter((email) => !live.has(email))
      .slice(seats.room);
    // A member can neither remove users nor add seats, so is told whom to ask.
    const toldAs =
      seats.room === Infinity || (await mayRestore()) ? 'admin' : 'signIn';
    if (refused.length > 0) {
      emails = emails.filter((email) => !refused.includes(email));
    }
    const existingUsers = found.filter((user) => !refused.includes(user.email));
    const activeUsers = existingUsers.filter((user) => !user.isDeleted);
    const deletedUsers = existingUsers.filter((user) => user.isDeleted);

    const activeEmails = activeUsers.map((user) => user.email);
    const deletedEmails = deletedUsers.map((user) => user.email);
    const pendingUsers = activeUsers.filter((user) => !user.hasLoggedIn);
    const pendingUserIds = pendingUsers.map((user) => user._id).filter(Boolean);

    const blockedPendingUserIds = new Set(
      pendingUserIds.length > 0
        ? await getCredentialRepository().blockedUserIds(orgId, pendingUserIds)
        : [],
    );
    const pendingUsersToReinvite = pendingUsers.filter(
      (user) => user._id && !blockedPendingUserIds.has(user._id),
    );

    const emailsForNewAccounts = emails.filter(
      (email) =>
        !activeEmails.includes(email) && !deletedEmails.includes(email),
    );

    // The pending accounts this invite makes admins: one list for the count,
    // the promotion and the undo, so an account that already was an admin is
    // never demoted by a refused batch.
    const pendingToPromote =
      inviteRole === 'admin'
        ? pendingUsersToReinvite.filter(
            (user) => normalizeUserRole(user.role) !== 'admin',
          )
        : [];
    const additionalAdmins =
      inviteRole === 'admin'
        ? emailsForNewAccounts.length +
          deletedUsers.length +
          pendingToPromote.length
        : 0;
    // Fast refusal before anything is written; the count that holds is the
    // one writeEnsuringAdminCap makes after the grant.
    await assertCanPromoteAdmin(orgId, additionalAdmins);

    // Its erasure has started: restoring it now would race the purge (the restore also skips such an account).
    if (deletedUsers.some((user) => user.purge?.requestedAt !== undefined)) {
      throw new ConflictError(USER_BEING_PURGED);
    }

    await closeBeforeReturn(
      this.config,
      orgId,
      deletedUsers.map((user) => user._id),
    );
    // Access to project files that an earlier removal left them. For all of them before any comes back: when one fails,
    // nobody is restored and the invite can be sent again. Not in the turn below, as it waits on another service: it ends
    // only what a removed person should not have, also when their seat is gone by then.
    const stayRemoved = new Set<string>();
    for (const removed of deletedUsers) {
      await ProjectFileAccessService.endForRestore(
        this.config,
        orgId,
        removed._id,
        removed.purge,
        readAt,
      );
      // A delete that stopped may not have come to these: whoever is invited back starts without the earlier ones. One
      // for whom that fails stays removed, and keeps nobody else back.
      try {
        await endEarlierAccess(removed, this.config.rsAvailable === 'true');
      } catch (error) {
        this.logger.error('Earlier access of an invited user not ended', {
          orgId,
          userId: removed._id,
          errorType: error instanceof Error ? error.name : typeof error,
        });
        stayRemoved.add(removed._id);
      }
    }
    const comingBack = deletedUsers.filter(({ _id }) => !stayRemoved.has(_id));
    const recordRestores = async (): Promise<void> => {
      if (comingBack.length === 0) return;
      const now = await users.listByEmails(
        orgId,
        comingBack.map((user) => user.email),
      );
      // While this invite waited, another request may have restored one of them, or removed them anew. Read the list
      // again then: what was ended above belongs to one removal.
      const sameRemoval = ({ _id, deletedAt }: UserDto): boolean =>
        now.some(
          (user) =>
            user._id === _id &&
            user.isDeleted &&
            removedAt(user.deletedAt)?.getTime() ===
              removedAt(deletedAt)?.getTime(),
        );
      if (!comingBack.every(sameRemoval)) {
        throw new UniqueConstraintError('An invited account changed meanwhile');
      }
      // Recorded before the accounts come back, and nothing is restored without it:
      // it ends every token issued before the restore, including any minted while
      // the deletion was still running.
      await getActivityRepository().recordMany(
        comingBack.map((user) => ({
          orgId,
          userId: user._id,
          email: user.email,
          activityType: userActivitiesType.ACCOUNT_RESTORED,
          ipAddress: 'system',
        })),
      );
    };

    // Every write that can make an admin, with the role granted last in one
    // statement: without a replica set, a batch that fails partway has made
    // nobody an admin.
    const grant = async (tx?: Tx): Promise<InviteGrant> => {
      // Without a transaction, `undoGrant` demotes by the list made above. Whoever another request made an admin since is
      // not this invite's to demote: read the list again then. Nobody else makes admins from here on, under the lease.
      if (!tx && pendingToPromote.length > 0) {
        const now = await users.listByEmails(
          orgId,
          pendingToPromote.map((user) => user.email),
        );
        if (
          now.some(
            (user) =>
              !user.isDeleted && normalizeUserRole(user.role) === 'admin',
          )
        ) {
          throw new UniqueConstraintError('An invited account is an admin now');
        }
      }
      // First, as the only write another invite can refuse: nothing else is done then.
      const created =
        emailsForNewAccounts.length > 0
          ? await users.createMany(
              orgId,
              emailsForNewAccounts.map((email) => ({
                email,
                isDeleted: false,
                hasLoggedIn: false,
                role: 'member' as const,
              })),
              tx,
            )
          : [];
      const restored =
        comingBack.length > 0
          ? await users.restoreByEmails(
              orgId,
              comingBack.map((user) => user.email),
              tx,
            )
          : [];
      if (inviteRole === 'admin') {
        const ids = [...restored, ...created, ...pendingToPromote]
          .map((user) => user._id)
          .filter(Boolean);
        if (ids.length > 0) await users.promoteToAdmin(orgId, ids, tx);
      }
      return { restoredUsers: restored, newUsers: created };
    };
    // Without a replica set, a batch that went over the cap (or whose re-count
    // failed, see writeEnsuringAdminCap) is taken back: new accounts deleted,
    // promoted accounts demoted, restored accounts demoted and then removed
    // again (only members are ever removed, and setRole skips removed rows).
    const undoGrant = async ({
      restoredUsers: restored,
      newUsers: created,
    }: InviteGrant): Promise<void> => {
      for (const user of created) await users.deleteById(user._id);
      for (const user of pendingToPromote) {
        await users.setRole(orgId, user._id, 'member');
      }
      for (const user of restored) {
        await users.setRole(orgId, user._id, 'member');
        await users.markDeleted(orgId, user._id);
      }
    };
    const { restoredUsers, newUsers } = await addWithSeats(
      emailsForNewAccounts.length + comingBack.length,
      toldAs,
      async () => {
        await recordRestores();
        return additionalAdmins > 0
          ? writeEnsuringAdminCap(
              orgId,
              this.config.rsAvailable === 'true',
              grant,
              undoGrant,
            )
          : grant();
      },
    );

    // shortcut: the audit lines and mails below use what was read before the grant, so an account removed
    // meanwhile (or, on standalone Mongo, created by this invite and removed before the grant) still gets its
    // restore/promote/new_admin line, mail and reinvited count; re-read the accounts inside the grant to fix it.
    for (const restored of restoredUsers) {
      auditUserChange('user.restore', restored._id, 'invite');
    }
    // Nothing that can fail stands between the restore and this, and one person's failure keeps nobody else from theirs;
    // the first one is thrown once everything else is done. A restore an earlier invite could not finish is finished here.
    let failed: Error | undefined;
    for (const user of [
      ...restoredUsers,
      ...activeUsers.filter((u) => u.purge?.restoredAt !== undefined),
    ]) {
      const failure = await this.finishRestore(orgId, user);
      failed ??= failure;
    }

    for (const { _id: userId } of existingUsers) {
      if (stayRemoved.has(userId)) continue;
      if (hasGroups) {
        await groups.addMemberToGroups(orgId, groupIds, userId);
        auditMemberships('group.member.add', [userId], groupIds, foundGroups);
      }
      await groups.addToEveryone(orgId, userId);
    }

    for (const created of newUsers) {
      auditUserChange('user.invite', created._id, 'new');
      if (inviteRole === 'admin') {
        auditUserChange('user.role.change', created._id, 'new_admin');
      }
    }

    if (newUsers.length + restoredUsers.length > 0) {
      await getSeatGuard().afterChange();
    }

    if (inviteRole === 'admin') {
      const restoredMembers = restoredUsers.filter(
        (user) => normalizeUserRole(user.role) !== 'admin',
      );
      for (const promoted of [...restoredMembers, ...pendingToPromote]) {
        auditUserChange('user.role.change', promoted._id, 'promote');
      }
    }

    // Password-auth is an org-wide setting, so resolve it once for the whole
    // batch instead of once per recipient (previously N internal HTTP calls).
    // Any user in the org yields the same answer; probe with the first we have.
    const probeUserId =
      newUsers[0]?._id?.toString() ??
      pendingUsersToReinvite[0]?._id?.toString() ??
      restoredUsers[0]?._id?.toString();
    let isPasswordAuthEnabled = false;
    if (probeUserId !== undefined && probeUserId !== '') {
      const authToken = fetchConfigJwtGenerator(
        probeUserId,
        orgId,
        this.config.scopedJwtSecret,
      );
      const authResult =
        await this.authService.passwordMethodEnabled(authToken);
      if (authResult.statusCode !== 200) {
        throw new InternalServerError('Error fetching auth methods');
      }
      isPasswordAuthEnabled = Boolean(authResult.data?.isPasswordAuthEnabled);
    }

    const mailFailed: string[] = [];
    let mailErrorCode: number | undefined;
    const newUserByEmail = new Map(newUsers.map((user) => [user.email, user]));
    const pendingUserByEmail = new Map(
      pendingUsersToReinvite.map((user) => [user.email, user]),
    );
    const emailsForPendingAccounts = pendingUsersToReinvite
      .map((user) => user.email)
      .filter((email): email is string => Boolean(email));
    const emailsForInvites = [
      ...emailsForNewAccounts,
      ...emailsForPendingAccounts,
    ];

    for (let i = 0; i < emailsForInvites.length; ++i) {
      const email = emailsForInvites[i];
      if (email === undefined || email === '') continue;
      const pendingUser = pendingUserByEmail.get(email);
      const userId = pendingUser?._id ?? newUserByEmail.get(email)?._id;
      if (userId === undefined || userId === '') {
        throw new InternalServerError(
          'User ID missing while inviting user. Please ensure user creation was successful.',
        );
      }
      if (!pendingUser) {
        if (hasGroups) {
          await groups.addMemberToGroups(orgId, groupIds, userId);
          auditMemberships('group.member.add', [userId], groupIds, foundGroups);
        }
        await groups.addToEveryone(orgId, userId);
        const event: Event = {
          eventType: EventType.NewUserEvent,
          timestamp: Date.now(),
          payload: {
            orgId: orgId,
            userId: userId,
            email,
            syncAction: SyncAction.Immediate,
          },
        };
        // A concurrent request may have disconnected the shared producer;
        // start() is idempotent and reconnects so the event isn't dropped.
        await this.eventService.start();
        await this.eventService.publishEvent(event);
      }

      const statusCode = await this.sendInviteMail(
        email,
        userId,
        orgId,
        inviterName,
        org,
        false,
        isPasswordAuthEnabled,
      );
      if (statusCode !== 200) {
        mailFailed.push(email);
        mailErrorCode = statusCode;
      } else {
        emitPlatformEvent('user.invited', { orgId, userId });
        if (pendingUser) auditUserChange('user.invite', userId, 'reinvite');
      }
    }

    for (let i = 0; i < restoredUsers.length; ++i) {
      const email = restoredUsers[i]?.email;
      const userId = restoredUsers[i]?._id;
      if (email === undefined || email === '') {
        continue;
      }
      if (!userId) {
        throw new InternalServerError(
          'User ID missing while inviting restored user. Please ensure user restoration was successful.',
        );
      }
      const statusCode = await this.sendInviteMail(
        email,
        userId,
        orgId,
        inviterName,
        org,
        true,
        isPasswordAuthEnabled,
      );
      if (statusCode !== 200) {
        mailFailed.push(email);
        mailErrorCode = statusCode;
      } else {
        emitPlatformEvent('user.invited', { orgId, userId });
      }
    }

    if (failed) throw failed;

    return {
      invited: newUsers.length,
      restored: restoredUsers.length,
      reinvited: pendingUsersToReinvite.length,
      alreadyActive: activeUsers.length - pendingUsersToReinvite.length,
      mailFailed,
      mailErrorCode,
      refused: [...refused, ...needAdmin],
      refusedReason: refusedBecause(
        refused.length > 0 ? seats.refusal[toldAs] : undefined,
        needAdmin.length > 0 ? RESTORE_NEEDS_ADMIN : undefined,
      ),
      notRestored: deletedUsers
        .filter(({ _id }) => stayRemoved.has(_id))
        .map(({ email }) => email),
    };
  }

  /**
   * What the delete handed to the heir comes back to the restored person, and the connectors service does the same for the
   * graph on userAdded. Until all of it is written the account keeps what is to be given back (`purge.restoredAt`), so the
   * next invite, resent invite or removal of the person runs this again. Returns the first error instead of throwing it.
   */
  private async finishRestore(
    orgId: string,
    { _id: userId, email, purge }: UserDto,
  ): Promise<Error | undefined> {
    if (!userId || !email) return undefined;
    const restoredAt = purge?.restoredAt;
    let failed: Error | undefined;
    const report = (message: string, error: unknown): void => {
      const failure = error instanceof Error ? error : new Error(String(error));
      this.logger.error(message, {
        userId,
        heirUserId: purge?.heirUserId,
        projectIds: purge?.handedOverProjects,
        error: failure.name,
      });
      failed ??= failure;
    };
    let returned: Partial<UserAddedEvent>;
    try {
      const returnedCollections = await giveBackProjects(orgId, userId, purge);
      // Another run finished this restore: nothing is left to do or to announce.
      if (returnedCollections === null) return undefined;
      returned = { returnedCollections };
      if (returnedCollections.length > 0 && purge?.heirUserId)
        returned.heirUserId = purge.heirUserId;
    } catch (error) {
      report('Projects not given back to the restored user', error);
      returned = { projectsToFollow: true };
    }
    try {
      if (
        restoredAt !== undefined &&
        !(await giveBackDashboards(orgId, userId, purge))
      )
        return undefined;
    } catch (error) {
      report('Dashboards not given back to the restored user', error);
    }
    try {
      await this.eventService.start();
      const users = getUserRepository();
      await createUnitOfWork(this.config.rsAvailable === 'true').run(
        async (tx) => {
          // Closed meanwhile, and the person may be removed again: a late event would bring them back in the graph.
          if (
            restoredAt !== undefined &&
            !(await users.holdOpenRestore(orgId, userId, restoredAt, tx))
          )
            return;
          await this.eventService.publishEvent(
            {
              eventType: EventType.NewUserEvent,
              timestamp: Date.now(),
              payload: {
                orgId,
                userId,
                email,
                syncAction: SyncAction.Immediate,
                restored: true,
                ...returned,
              },
            },
            tx,
          );
          if (!failed && restoredAt !== undefined)
            await users.setOpenRestore(orgId, userId, restoredAt, null, tx);
        },
      );
    } catch (error) {
      report(
        'Restored user not announced; what was handed over is not given back',
        error,
      );
    }
    await checkOwnedSoon(orgId, userId);
    return failed;
  }

  /**
   * A user added one at a time gets the mail a bulk invite sends, but only when the org has SMTP: this route never
   * required it. A demo account has its own password and no real inbox. Never throws.
   */
  protected async inviteCreatedUser(
    req: AuthenticatedUserRequest,
    user: { _id: string; email: string },
    orgId: string,
  ): Promise<void> {
    try {
      if (!eventIsLive('user.invited')) return;
      if (!user.email || isDemoAccountEmail(user.email)) return;
      const authResult = await this.authService.passwordMethodEnabled(
        fetchConfigJwtGenerator(user._id, orgId, this.config.scopedJwtSecret),
      );
      // Without the answer the mail could carry the wrong way to sign in.
      if (authResult.statusCode !== 200) return;
      await this.sendInviteMail(
        user.email,
        user._id,
        orgId,
        req.user?.fullName as string | undefined,
        await getOrgRepository().getLive(orgId),
        false,
        Boolean(
          (authResult.data as { isPasswordAuthEnabled?: boolean } | undefined)
            ?.isPasswordAuthEnabled,
        ),
        true,
      );
    } catch (error) {
      this.logger.warn('Could not send the invite of a created user', {
        error_class: classifyError(error),
      });
    }
  }

  private async sendInviteMail(
    email: string,
    userId: string,
    orgId: string,
    inviterName: string | undefined,
    org: { registeredName?: string; shortName?: string } | null,
    rejoin: boolean,
    isPasswordAuthEnabled: boolean,
    ifSmtpConfigured = false,
  ): Promise<number> {
    const subject = `You are invited to ${rejoin ? 're-join' : 'join'} ${org?.registeredName} `;
    const invitee = inviterName;
    const orgName = org?.shortName || org?.registeredName;

    // A transport failure for one recipient must not abort the rest of the
    // batch: return a non-200 so the caller records it in mailFailed instead.
    try {
      // Always queued: even a handful of sequential inline sends can hold the
      // request for minutes when SMTP is slow.
      const result = await this.mailService.sendMail({
        emailTemplateType: 'appuserInvite',
        initiator: {
          jwtAuthToken: mailJwtGenerator(email, this.config.scopedJwtSecret),
          orgId: orgId,
        },
        usersMails: [email],
        subject,
        templateData: {
          invitee,
          orgName,
          ...(rejoin && { rejoin }),
          ...(!isPasswordAuthEnabled && {
            link: `${this.config.frontendUrl}/sign-in`,
          }),
        },
        ...(isPasswordAuthEnabled && {
          passwordResetLinkFor: { userId, orgId: orgId, email },
        }),
        deliverAsync: true,
        ...(ifSmtpConfigured && { ifSmtpConfigured }),
      });
      return result.statusCode;
    } catch (error) {
      this.logger.error('Sending the invitation failed', { error });
      return 500;
    }
  }

  protected async notifyInviteResult(
    userId: string | undefined,
    orgId: string,
    summary: InviteResult & { invalid: string[] },
  ): Promise<void> {
    if (userId === undefined || userId === '') return;
    const parts = [
      `${summary.invited} invited`,
      `${summary.reinvited} re-invited`,
      `${summary.restored} restored`,
      `${summary.alreadyActive} already members`,
      `${summary.invalid.length} invalid`,
    ];
    if (summary.mailFailed.length > 0) {
      parts.push(`${summary.mailFailed.length} failed to email`);
    }
    if (summary.refused.length > 0) {
      parts.push(
        `${summary.refused.length} not added: ${summary.refusedReason ?? ''}`,
      );
    }
    if (summary.notRestored.length > 0) {
      parts.push(
        `${summary.notRestored.length} not brought back, please invite them again`,
      );
    }
    const severity =
      summary.mailFailed.length > 0 ||
      summary.notRestored.length > 0 ||
      summary.invalid.length > 0 ||
      summary.refused.length > 0
        ? 'warning'
        : 'success';
    await this.publishInviteNotification(
      userId,
      orgId,
      'Bulk invite finished',
      parts.join(', '),
      severity,
      {
        invalid: summary.invalid,
        mailFailed: summary.mailFailed,
        refused: summary.refused,
        notRestored: summary.notRestored,
      },
    );
  }

  protected async notifyInviteFailure(
    userId: string | undefined,
    orgId: string,
  ): Promise<void> {
    if (userId === undefined || userId === '') return;
    await this.publishInviteNotification(
      userId,
      orgId,
      'Bulk invite failed',
      'The uploaded file could not be processed. Please try again.',
      'error',
      {},
    );
  }

  protected async publishInviteNotification(
    userId: string,
    orgId: string,
    title: string,
    message: string,
    severity: string,
    payload: Record<string, unknown>,
  ): Promise<void> {
    try {
      await this.notificationProducer.start();
      await this.notificationProducer.publishEvent({
        eventType: NotificationEventType.NewNotificationEvent,
        timestamp: Date.now(),
        payload: {
          orgId: orgId,
          type: 'user.bulkInvite',
          recipientUserIds: [userId],
          title,
          message,
          severity,
          status: 'unread',
          payload,
        } as unknown as NotificationEventPayload,
      });
    } catch (error) {
      this.logger.error('Failed to publish bulk invite notification', {
        error,
      });
    }
  }

  async listUsers(
    req: AuthenticatedUserRequest,
    res: Response,
    next: NextFunction,
  ): Promise<void> {
    try {
      const orgId = req.user?.orgId;
      const userId = req.user?.userId;
      if (!orgId) {
        throw new BadRequestError('Organization ID is required');
      }
      if (!userId) {
        throw new BadRequestError('User ID is required');
      }

      const { page, limit, search, includeServiceAccounts } = req.query;

      // Validate search parameter for XSS and format specifiers
      if (search) {
        try {
          validateNoXSS(String(search), 'search parameter');
          validateNoFormatSpecifiers(String(search), 'search parameter');

          if (String(search).length > 1000) {
            throw new BadRequestError(
              'Search parameter too long (max 1000 characters)',
            );
          }
        } catch (error: any) {
          throw new BadRequestError(
            error.message ||
              'Search parameter contains potentially dangerous content',
          );
        }
      }

      const queryParams = new URLSearchParams();
      if (page) queryParams.append('page', String(page));
      if (limit) queryParams.append('limit', String(limit));
      if (search) queryParams.append('search', String(search));
      // Forwarded, not decided here: the connector service holds the query that
      // returns these rows, and it checks the caller's role before honouring it.
      if (includeServiceAccounts === 'true') {
        queryParams.append('includeServiceAccounts', 'true');
      }
      const queryString = queryParams.toString();

      const aiCommandOptions: AICommandOptions = {
        uri: `${this.config.connectorBackend}/api/v1/entity/user/list?${queryString}`,
        headers: {
          ...(req.headers as Record<string, string>),
          'Content-Type': 'application/json',
        },
        method: HttpMethod.GET,
      };
      const aiCommand = new AIServiceCommand<GraphUserListResponse>(
        aiCommandOptions,
      );
      const aiResponse = await aiCommand.execute();
      if (aiResponse && aiResponse.statusCode !== 200) {
        throw new BadRequestError('Failed to get users');
      }
      const data = aiResponse.data;
      const usersArray = data?.users ?? [];

      const userMongoIds = usersArray.map((u) => u.userId).filter(Boolean);

      if (userMongoIds.length > 0) {
        // Parallel: fetch DPs, mongo user docs (hasLoggedIn), and group memberships
        const [dpDocs, mongoUsers, groupDocs] = await Promise.all([
          getPictureRepository().listSet(orgId as string, userMongoIds),
          getUserRepository().listSummariesByIds(orgId as string, userMongoIds),
          getGroupRepository().summariesForUsers(orgId as string, userMongoIds),
        ]);

        // Build lookup maps
        const dpMap = new Map<string, string>();
        for (const dp of dpDocs) {
          if (dp.userId && dp.pic) {
            const mime = dp.mimeType || 'image/jpeg';
            dpMap.set(dp.userId, `data:${mime};base64,${dp.pic}`);
          }
        }

        const mongoUserMap = new Map<
          string,
          { hasLoggedIn?: boolean; fullName?: string; role?: string }
        >();
        for (const mu of mongoUsers) {
          mongoUserMap.set(mu._id, {
            hasLoggedIn: mu.hasLoggedIn,
            fullName: mu.fullName,
            role: mu.role,
          });
        }

        // Build per-user groups
        const userGroupsMap = new Map<string, UserGroupSummary[]>();
        for (const g of groupDocs) {
          for (const uid of g.users) {
            const uidStr = uid;
            if (!userGroupsMap.has(uidStr)) {
              userGroupsMap.set(uidStr, []);
            }
            userGroupsMap.get(uidStr)!.push({
              _id: g._id,
              name: g.name,
              type: g.type,
            });
          }
        }

        // Enrich each user
        for (const user of usersArray) {
          const uid = user.userId;
          if (!uid) continue;
          if (dpMap.has(uid)) user.profilePicture = dpMap.get(uid);
          const mu = mongoUserMap.get(uid);
          if (mu) {
            user.hasLoggedIn = mu.hasLoggedIn ?? true;
            if (!user.name && mu.fullName) user.name = mu.fullName;
          }
          const groups = userGroupsMap.get(uid) ?? [];
          user.userGroups = groups;
          user.groupCount = groups.filter((g) => g.type !== 'everyone').length;
          const mongoRole = mongoUserMap.get(uid)?.role;
          user.role = toDisplayUserRole(mongoRole);
        }
      }

      // The same rule as the other directory reads: with HIDE_EMAIL on, no row carries an email.
      res.status(HTTP_STATUS.OK).json(
        Array.isArray(data?.users)
          ? {
              ...data,
              users: data.users.map((u: object) =>
                withoutOthersInstructions(
                  withoutHiddenEmail(u),
                  req.user?.userId,
                ),
              ),
            }
          : data,
      );
    } catch (error: any) {
      next(error);
    }
  }

  async emailChange(
    email: string,
    newEmail: string,
    user: Record<string, any>,
    // authToken: string,
  ) {
    try {
      if (!email) {
        throw new BadRequestError('Email is required');
      }
      const result = await this.sendValidateEmailIdEmail(user, newEmail);

      // The send's own status and words: `updateEmail` answers by them, `updateUser` only records the failure.
      if (result.statusCode !== 200) {
        return result;
      }
      return {
        statusCode: 200,
        data: 'Email change verification mail sent',
      };
      // res.status(200).send({ data: 'email change verification mail sent' });
      // return;
    } catch (error) {
      return {
        statusCode: 500,
        data: 'Failed to send email',
      };
    }
  }

  async sendValidateEmailIdEmail(user: Record<string, any>, newEmail: string) {
    try {
      const { validateEmailToken, mailAuthToken } =
        jwtGeneratorForValidateEmailLink(
          user.email,
          newEmail,
          user._id,
          user.orgId,
          this.config.scopedJwtSecret,
        );

      const validateEmailLink = `${this.config.frontendUrl}/reset-email#token=${validateEmailToken}`;
      const org = await getOrgRepository().getLive(String(user.orgId));
      const emailSentResponse = await this.mailService.sendMail({
        emailTemplateType: 'resetEmail',
        initiator: {
          jwtAuthToken: mailAuthToken,
          orgId: user.orgId?.toString(),
        },
        usersMails: [newEmail],
        subject: `${getBrandConfig().productName} | Verify your email !`,
        templateData: {
          orgName: org?.shortName || org?.registeredName,
          name: user.fullName,
          link: validateEmailLink,
        },
      });

      if (emailSentResponse.statusCode !== 200) {
        return emailSentResponse;
      }

      // Tell the current address too, so an account moved by someone who
      // has the user's session is not moved silently. Best effort: the
      // verification mail is what matters, and the change still needs the
      // link at the new address to be opened.
      const currentEmail = typeof user.email === 'string' ? user.email : '';
      const userIdForLog = String(user._id ?? '');
      try {
        const notice = await this.mailService.sendMail({
          emailTemplateType: 'emailChangeNotice',
          initiator: {
            jwtAuthToken: mailAuthToken,
            orgId: String(user.orgId ?? ''),
          },
          usersMails: [currentEmail],
          subject: `${getBrandConfig().productName} | Your email address is being changed`,
          templateData: {
            // An org saved with an empty short name still has a registered one.
            orgName: [org?.shortName, org?.registeredName].find(
              (orgName) => typeof orgName === 'string' && orgName !== '',
            ),
            name: user.fullName,
            newEmail,
          },
        });
        if (notice.statusCode !== 200) {
          this.logger.warn(
            'Email-change notice to the current address was not sent',
            { userId: userIdForLog, statusCode: notice.statusCode },
          );
        }
      } catch (noticeError) {
        this.logger.warn('Email-change notice to the current address failed', {
          userId: userIdForLog,
          error:
            noticeError instanceof Error
              ? noticeError.message
              : String(noticeError),
        });
      }

      return {
        statusCode: 200,
        data: 'mail sent',
      };
    } catch (error) {
      return {
        statusCode: 500,
        data: 'Failed to send email',
      };
    }
  }
}
