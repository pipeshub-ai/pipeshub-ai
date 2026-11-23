import { AsyncLocalStorage } from 'node:async_hooks';
import { NextFunction, Response } from 'express';
import { Logger } from '../services/logger.service';
import { AuthenticatedUserRequest } from '../middlewares/types';
import { isUserOrgAdmin } from '../../modules/user_management/services/user-admin.service';

/**
 * Explicit recovery from a stored secret that cannot be read (lost or changed SECRET_KEY).
 *
 * A write that would replace an unreadable value is refused (503 CONFIG_UNREADABLE) unless updateConfig finds a
 * ReplaceUnreadableGrant for the request. The grant exists only when ALL of these hold, decided in this file and
 * nowhere else:
 *  1. the JSON body carries `replaceUnreadable: true` (the field is removed from the body, so it is never stored);
 *  2. the caller is an interactive admin session: `req.user` from a session (not an OAuth or personal access token,
 *     which set `isOAuth`; not a service token, which never reaches `req.user`) with a user id, an org id and a live
 *     org-admin check;
 *  3. (in updateConfig) the key is one RECOVERY_SECRET_FIELDS lists and the new value supplies every secret field
 *     fresh, with no masked placeholder;
 *  4. (in updateConfig) the write is a compare-and-set against the unreadable bytes read, once: a concurrent change
 *     is a 409 CONFIG_CONFLICT, never retried into an overwrite.
 * Anything unknown fails closed: no grant.
 */
export const REPLACE_UNREADABLE_FIELD = 'replaceUnreadable';

export interface ReplaceUnreadableGrant {
  orgId: string;
  userId: string;
  reason: string;
}

const grantStorage = new AsyncLocalStorage<ReplaceUnreadableGrant>();

export const currentReplaceGrant = (): ReplaceUnreadableGrant | undefined =>
  grantStorage.getStore();

export const runWithReplaceGrant = <T>(
  grant: ReplaceUnreadableGrant,
  fn: () => T,
): T => grantStorage.run(grant, fn);

const logger = Logger.getInstance({ service: 'ReplaceUnreadable' });

/** One audit event per replaced key: who, where, why. Never a value. */
export const auditReplacedUnreadable = (
  configKey: string,
  grant: ReplaceUnreadableGrant,
): void => {
  logger.warn('audit: unreadable stored configuration replaced', {
    audit: true,
    event: 'config.replace_unreadable',
    configKey,
    orgId: grant.orgId,
    userId: grant.userId,
    reason: grant.reason,
  });
};

type AdminCheck = (userId: string, orgId: string) => Promise<boolean>;

/**
 * Route middleware: after `authenticate`, before validation and the handler. Binds a grant for the rest of the request
 * when conditions 1 and 2 hold; otherwise leaves the request as it was (an unreadable value still answers 503).
 */
export type ReplaceUnreadableMiddleware = (
  req: AuthenticatedUserRequest & { tokenPayload?: unknown },
  res: Response,
  next: NextFunction,
) => Promise<void>;

export const allowReplaceUnreadable = (
  isAdmin: AdminCheck = isUserOrgAdmin,
): ReplaceUnreadableMiddleware => {
  const middleware: ReplaceUnreadableMiddleware = async (
    req: AuthenticatedUserRequest & { tokenPayload?: unknown },
    _res: Response,
    next: NextFunction,
  ): Promise<void> => {
    const body = req.body as Record<string, unknown> | undefined;
    const requested = body?.[REPLACE_UNREADABLE_FIELD] === true;
    if (body && typeof body === 'object' && REPLACE_UNREADABLE_FIELD in body) {
      Reflect.deleteProperty(body, REPLACE_UNREADABLE_FIELD);
    }
    if (!requested) return next();

    const user = req.user;
    const userId: unknown = user?.userId;
    const orgId: unknown = user?.orgId;
    let grant: ReplaceUnreadableGrant | undefined;
    try {
      if (
        user &&
        user.isOAuth !== true &&
        req.tokenPayload === undefined &&
        typeof userId === 'string' &&
        userId !== '' &&
        typeof orgId === 'string' &&
        orgId !== '' &&
        (await isAdmin(userId, orgId))
      ) {
        grant = {
          orgId,
          userId,
          reason: 'explicit replace of an unreadable stored value',
        };
      }
    } catch {
      grant = undefined; // fail closed
    }
    if (!grant) return next();
    runWithReplaceGrant(grant, () => next());
  };
  // Named, so a route test can tell from the route's stack that a route is wired to it.
  return Object.defineProperty(middleware, 'name', {
    value: 'allowReplaceUnreadable',
  });
};
