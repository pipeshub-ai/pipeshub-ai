import { NextFunction, Response } from 'express';
import { AuthenticatedUserRequest } from '../../../libs/middlewares/types';
import { getOrgRepository } from '../../../libs/repositories/org';
import { getUserRepository } from '../../../libs/repositories/user';
import { NotFoundError } from '../../../libs/errors/http.errors';

const loadTarget = async (
  req: AuthenticatedUserRequest,
  next: NextFunction,
  find: 'getLive' | 'getAny',
): Promise<void> => {
  try {
    const org = await getOrgRepository().getLive(req.user?.orgId as string);

    if (!org) {
      throw new NotFoundError('Account not found');
    }
    const { id } = req.params;
    // JWT puts the acting user on req.user as { userId, orgId }. Downstream
    // handlers still expect the target user document here, but must keep the
    // actor id for privilege checks (e.g. role changes).
    const actorUserId = req.user?.userId;
    const actorUsedToken = req.user?.isOAuth === true;

    const user = await getUserRepository()[find](
      req.user?.orgId as string,
      id as string,
    );

    if (!user) {
      throw new NotFoundError('User not found');
    }
    req.user = user;
    if (actorUserId) {
      (req.user as any).userId = actorUserId;
    }
    // Session-only checks further down read this; losing it would make a token look like a session.
    if (actorUsedToken) {
      Object.assign(req.user, { isOAuth: true });
    }
    next();
  } catch (error) {
    next(error);
  }
};

export const userExists = (
  req: AuthenticatedUserRequest,
  _res: Response,
  next: NextFunction,
): Promise<void> => loadTarget(req, next, 'getLive');

/** For a delete, which may finish the clean-up of a person it removed; the handler refuses any other removed one. */
export const userExistsOrRemoved = (
  req: AuthenticatedUserRequest,
  _res: Response,
  next: NextFunction,
): Promise<void> => loadTarget(req, next, 'getAny');
