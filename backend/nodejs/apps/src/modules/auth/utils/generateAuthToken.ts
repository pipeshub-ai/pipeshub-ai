import {
  newSessionStart,
  SESSION_EXPIRED_MESSAGE,
} from '../../../libs/utils/user-session.utils';
import { sessionStartAfter } from '../../../libs/utils/session-clock';
import { activityEndsSession } from '../../../libs/utils/userActivities.utils';
import { getActivityRepository } from '../../../libs/repositories/activity';
import { authRefusal } from './sign-in-audit';
import {
  ForbiddenError,
  NotFoundError,
  UnauthorizedError,
} from '../../../libs/errors/http.errors';
import {
  authJwtGenerator,
  fetchConfigJwtGenerator,
} from '../../../libs/utils/createJwt';
import { findActiveOrgById } from '../../user_management/utils/org.utils';
import { normalizeUserRole } from '../../user_management/services/user-admin.service';
import { getUserRepository } from '../../../libs/repositories/user';
import { isValidId } from '../../../libs/repositories/ids';
import { inAccountOrg } from '../../../libs/context/orgContext';

export const SERVICE_ACCOUNT_SIGN_IN_MESSAGE =
  'Service accounts cannot sign in. Use a service token instead.';

export const DISABLED_ACCOUNT_SIGN_IN_MESSAGE =
  'This account is disabled. Ask an administrator to re-enable it.';

/**
 * Issues the session token that every interactive sign-in ends with.
 *
 * Every sign-in method and the refresh exchange converge here, which makes this
 * the one place worth checking whether this account is allowed a session at
 * all. Two kinds are not: service accounts, which exist to be authenticated as
 * by machines and never by people, and accounts an administrator has disabled.
 *
 * The check reads `kind`, `isDisabled` and the role from the database rather than from
 * the `user` object it was handed, because callers build that object in
 * different ways — one of them from an internal HTTP response whose field set
 * is decided elsewhere. A guard that can be defeated by an upstream projection
 * dropping a field is not a guard, and this one fails closed: if the record
 * cannot be found, no token is issued.
 *
 * `sessionStart` is when the session began: before the first credential of the
 * sign-in was checked, or the start a refreshed session carries. The account is
 * read after it, and whatever ended the account's sessions since then ends this
 * one too: the person signs in again.
 *
 * Note that this deliberately does not touch OAuth access tokens or personal
 * access tokens. Those are minted by the OAuth provider, and in the next phase
 * a service account being able to hold one is the entire point.
 */
export async function generateAuthToken(
  user: Record<string, any>,
  jwtSecret: string,
  sessionStart?: number,
) {
  // Same normalisation the org lookup does, and for the same reason: a
  // freshly provisioned user is a Mongoose document, so its _id is an
  // ObjectId rather than a string. Anything that is not a real id falls
  // through the guard and is refused without touching the database, rather
  // than surfacing as an unhandled cast error.
  const rawId: unknown = user._id;
  const userId =
    rawId != null && typeof rawId === 'object'
      ? (rawId as { toString(): string }).toString()
      : rawId;
  if (typeof userId !== 'string' || !isValidId(userId)) {
    throw new NotFoundError('User not found');
  }

  // Read as the account's org: a sign-in that exchanges an address-verified session has none bound yet.
  const orgId = String(user.orgId);
  if (!isValidId(orgId)) {
    throw new NotFoundError('Organization not found');
  }
  const start = sessionStart ?? (await newSessionStart(orgId, userId));
  // The reads run as that org: the org read too needs it bound on PostgreSQL.
  const { org, storedRole } = await inAccountOrg(
    orgId,
    userId,
    'sign-in',
    async () => {
      const account = await getUserRepository().getAccountState(userId);
      if (!account) {
        throw new NotFoundError('User not found');
      }
      if (account.kind === 'service') {
        throw new ForbiddenError(SERVICE_ACCOUNT_SIGN_IN_MESSAGE);
      }
      if (account.isDisabled) {
        throw new ForbiddenError(DISABLED_ACCOUNT_SIGN_IN_MESSAGE);
      }
      const ending = await getActivityRepository().latestSessionEnding(
        userId,
        orgId,
      );
      if (ending && activityEndsSession(ending, start)) {
        // The clock is known to within a few milliseconds: the next sign-in should begin surely after this ending. The
        // credential is used up, so the answer is the same however long that takes: start again.
        await sessionStartAfter(ending.createdAt?.getTime()).catch(
          () => undefined,
        );
        throw authRefusal(
          new UnauthorizedError(SESSION_EXPIRED_MESSAGE),
          'session_ended',
        );
      }
      return {
        org: await findActiveOrgById(user.orgId),
        storedRole: account.role,
      };
    },
  );
  if (!org) {
    throw new NotFoundError('Organization not found');
  }
  const accountType = org?.accountType;
  // The stored role, read after the session began; default member so post-migration login still issues a valid claim.
  const role = normalizeUserRole(storedRole ?? user.role) ?? 'member';

  return authJwtGenerator(
    jwtSecret,
    user.email,
    user._id,
    user.orgId,
    user.fullName,
    accountType,
    role,
    undefined,
    start,
  );
}

export async function generateFetchConfigAuthToken(
  user: Record<string, any>,
  scopedJwtSecret: string,
) {
  return fetchConfigJwtGenerator(user._id, user.orgId, scopedJwtSecret);
}
