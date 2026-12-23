import { Types } from 'mongoose';
import { getUserRepository } from '../user';

/** Which of `userIds` still have an account in the org. */
export async function liveAccounts(
  orgId: string,
  userIds: readonly string[],
): Promise<ReadonlySet<string>> {
  const ids = userIds.filter((id) => Types.ObjectId.isValid(id));
  if (ids.length === 0) return new Set();
  const users = await getUserRepository().listLiveByIds(orgId, ids);
  return new Set(users.map((user) => user._id));
}
