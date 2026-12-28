import { findOrgAdminUserIds } from '../../user_management/services/user-admin.service';

/** Every admin of the org except the person who made the change, who already knows. */
export async function otherOrgAdminIds(
  orgId: string,
  actorId: string,
): Promise<string[]> {
  const ids = await findOrgAdminUserIds(orgId);
  return ids.map(String).filter((id) => id !== actorId);
}

/** One notice for a quick run of identical changes: the minute they were made. */
export const minuteBucket = (at: number = Date.now()): number =>
  Math.floor(at / 60_000);
