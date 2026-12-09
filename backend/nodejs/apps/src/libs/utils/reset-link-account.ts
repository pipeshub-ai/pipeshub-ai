import { getActivityRepository } from '../repositories/activity';
import { userActivitiesType } from './userActivities.utils';

/**
 * Why a password-reset or invite link may no longer set a password, or null when it may: the account it was issued to
 * is not live (`account`, read by the caller: removed or purged), or it was removed after the link was issued. A
 * removal voids the link for good, so a restored account needs a new one.
 */
export async function resetLinkRefusal(
  account: unknown,
  userId: string,
  issuedAtSeconds: number | undefined,
): Promise<'unknown_user' | 'link_used' | null> {
  if (!account) return 'unknown_user';
  if (issuedAtSeconds === undefined) return 'link_used';
  const ended = await getActivityRepository().listSessionEndingSince(
    [userId],
    new Date(issuedAtSeconds * 1000),
  );
  return ended.some(
    (a) => a.activityType === userActivitiesType.ACCOUNT_DELETED,
  )
    ? 'link_used'
    : null;
}
