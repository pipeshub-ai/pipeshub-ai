import { MissingOrgContext } from '../../../libs/context/orgContext';
import { getIdentityPort } from '../../../libs/repositories/identity';
import { asOrg } from '../../../libs/repositories/pg-util';
import { getUserRepository } from '../../../libs/repositories/user';

const MAX_ORGS_PER_EMAIL = 20;

/**
 * Every live account at an address, one per org. The Mongo store reads across orgs; the PostgreSQL store holds one
 * org and refuses without an org bound, so there it reads as that org, which the server looks up itself.
 */
export async function membershipsOf(
  email: string,
): Promise<{ orgId: string; userId: string }[]> {
  const users = getUserRepository();
  let found: Array<{ _id: unknown; orgId: unknown }>;
  try {
    found = await users.listLiveMembershipsByEmail(email);
  } catch (error) {
    if (!(error instanceof MissingOrgContext)) throw error;
    const only = await getIdentityPort().oldestOrgId();
    found =
      only === null
        ? []
        : await asOrg(only, () => users.listLiveMembershipsByEmail(email));
  }
  return found
    .slice(0, MAX_ORGS_PER_EMAIL)
    .map((u) => ({ orgId: String(u.orgId), userId: String(u._id) }));
}
