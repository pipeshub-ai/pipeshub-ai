import { ServiceUnavailableError } from '../../../libs/errors/http.errors';
import { getCredentialRepository } from '../../../libs/repositories/credential';
import { getUserRepository } from '../../../libs/repositories/user';

/** Whether an administrator who can sign in (live and not deactivated) has a password. */
export async function anAdminHasPassword(orgId: string): Promise<boolean> {
  try {
    const users = getUserRepository();
    const ids = await users.listAdminIds(orgId);
    if (ids.length === 0) return false;
    const active = (await users.listLiveByIds(orgId, ids))
      .filter((admin) => admin.isDisabled !== true)
      .map((admin) => admin._id);
    if (active.length === 0) return false;
    // Asked as yes or no: a password hash is never read for this.
    const withPassword = await getCredentialRepository().userIdsWithPassword(
      orgId,
      active,
      { usable: true },
    );
    return withPassword.length > 0;
  } catch (error) {
    throw new ServiceUnavailableError(
      "Couldn't check whether an administrator has a password, so nothing was changed. Try again in a moment.",
      { cause: error },
    );
  }
}
