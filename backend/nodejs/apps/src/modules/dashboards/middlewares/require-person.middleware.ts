import type { NextFunction, Response } from 'express';
import {
  ForbiddenError,
  UnauthorizedError,
} from '../../../libs/errors/http.errors';
import type { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import type { DashboardPerson } from '../../../libs/repositories/dashboard';
import { isValidId } from '../../../libs/repositories/ids';
import { getUserRepository } from '../../../libs/repositories/user';

const FOR_PEOPLE_ONLY = 'Dashboards are for people only';

/** Whose request it is, from the verified token; runs after `requirePerson`. */
export const personOf = (req: AuthenticatedUserRequest): DashboardPerson => {
  const { orgId, userId } = (req.user ?? {}) as Record<string, unknown>;
  if (
    typeof orgId !== 'string' ||
    typeof userId !== 'string' ||
    !isValidId(orgId) ||
    !isValidId(userId)
  )
    throw new UnauthorizedError('Authentication required');
  return { orgId, userId };
};

/** `personOf`, once they are known to be a live member now; refuses as `requirePerson` does. */
export async function livePersonOf(
  req: AuthenticatedUserRequest,
): Promise<DashboardPerson> {
  const person = personOf(req);
  if (req.user?.isOAuth === true && req.user.principalKind !== 'human')
    throw new ForbiddenError(FOR_PEOPLE_ONLY);
  const account = await getUserRepository().getAuthSnapshot(
    person.orgId,
    person.userId,
  );
  if (!account || account.isDisabled)
    throw new UnauthorizedError('Authentication required');
  if (account.kind === 'service') throw new ForbiddenError(FOR_PEOPLE_ONLY);
  return person;
}

/**
 * Admits a person who is a member of the token's organisation now, read at every request: a session names an organisation, and
 * its own check asks only whether the account lives. An app's own token and a service account stand for nobody: they keep no
 * dashboards, and there is nobody whose records a tile could count.
 */
export async function requirePerson(
  req: AuthenticatedUserRequest,
  _res: Response,
  next: NextFunction,
): Promise<void> {
  try {
    await livePersonOf(req);
    next();
  } catch (error) {
    next(error);
  }
}
