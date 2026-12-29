import { getUserRepository } from '../../../libs/repositories/user';
import { getCredentialRepository } from '../../../libs/repositories/credential';
import { OWNER_DEACTIVATED } from '../../../libs/repositories/oauth-token';
import {
  createUnitOfWork,
  unitsAreAtomic,
} from '../../../libs/repositories/doc-store';
import { isReplicaSet } from '../../../libs/utils/replica-set';
import type { AppConfig } from '../../tokens_manager/config/config';
import type { PrincipalDeactivationPort } from '../../agent-harness/application/principal-deactivation';
import { closeBeforeReturn } from './account-return.service';
import { appendEntityEvent, EventType } from './entity_events.service';
import {
  oauthUserTokenRevoker,
  type UserTokenRevoker,
} from './user-token-revoker';

/** What switching a sample account off stops besides its sign-in (SEC-AZ-08). */
export interface SampleAccountStops {
  tokens?: UserTokenRevoker;
  /** The harness's; null when the harness is not composed (no runs, no schedules). */
  deactivation?: PrincipalDeactivationPort | null;
}

/** Reserved domain of the bundled demo personas (RFC 2606 `.example`). */
export const DEMO_ACCOUNT_DOMAIN = 'acme-demo.example';

export function isDemoAccountEmail(email: unknown): boolean {
  return (
    typeof email === 'string' &&
    email.trim().toLowerCase().endsWith(`@${DEMO_ACCOUNT_DOMAIN}`)
  );
}

/**
 * Let the org's sample accounts (Alice, Bob, ...) sign in, or stop them.
 * They were created with a shared starting password, so they are switched off
 * with the demo. Never the person making the change, whatever their address.
 * `isDisabled` refuses new sign-ins and ends existing sessions; switching
 * them off also revokes their tokens and stops their harness runs and
 * schedules, as an admin's deactivation does (SEC-AZ-08). Switching them on
 * goes through the one step every way back takes; without `config` the store
 * leaves off whoever still needs it.
 */
export async function setSampleAccountsSignIn(
  orgId: string,
  callerUserId: string,
  enabled: boolean,
  stops: SampleAccountStops = {},
  config?: Pick<AppConfig, 'connectorBackend' | 'scopedJwtSecret'>,
): Promise<number> {
  const users = getUserRepository();
  if (enabled && config) {
    const back = (await users.listAllLive(orgId)).filter(
      (user) =>
        isDemoAccountEmail(user.email) &&
        user.isDisabled === true &&
        user._id !== callerUserId,
    );
    await closeBeforeReturn(
      config,
      orgId,
      back.map((user) => user._id),
    );
  }
  // Read before the switch: these are the accounts whose handed-out work is then stopped.
  const switchedOff = enabled
    ? []
    : (await users.listAllLive(orgId)).filter(
        (user) =>
          isDemoAccountEmail(user.email) &&
          user.isDisabled !== true &&
          user._id !== callerUserId,
      );
  const changed = await users.setDisabledByEmailDomain(
    orgId,
    DEMO_ACCOUNT_DOMAIN,
    callerUserId,
    !enabled,
  );
  const tokens = stops.tokens ?? oauthUserTokenRevoker;
  for (const { _id: userId } of switchedOff) {
    await tokens.revokeEveryTokenForUser(userId, OWNER_DEACTIVATED);
    await stops.deactivation?.deactivate(orgId, userId, callerUserId);
  }
  return changed;
}

/** RFC 2606 `.invalid`: never a real address, so nothing can be sent to it or sign in with it. */
const releasedAddress = (userId: string): string =>
  `removed+${userId}@removed.invalid`;

/**
 * A removed sample account keeps its address, so the demo's accounts could
 * never be created again. It gives the address up and stays removed: the new
 * account is another person, and what the old one had goes with its own purge.
 */
export async function releaseRemovedSampleAddress(
  email: string,
  orgId: string,
): Promise<void> {
  // This org's leftovers only. An address held by another org's removed
  // account stays theirs; the unique index then refuses the create.
  const users = getUserRepository();
  for (const id of await users.listRemovedIdsByEmail(orgId, email)) {
    let written = false;
    // One commit: an address given up here is given up in the graph too.
    const released = await createUnitOfWork(isReplicaSet())
      .run(async (tx) => {
        const user = await users.releaseRemovedAddress(
          orgId,
          id,
          email,
          releasedAddress(id),
          tx,
        );
        if (user === null) return false;
        written = true;
        await appendEntityEvent(
          {
            eventType: EventType.UpdateUserEvent,
            timestamp: Date.now(),
            payload: {
              orgId,
              userId: id,
              email: user.email,
              ...(user.fullName && { fullName: user.fullName }),
              ...(user.firstName && { firstName: user.firstName }),
              ...(user.lastName && { lastName: user.lastName }),
              ...(user.designation && { designation: user.designation }),
            },
          },
          tx,
        );
        return true;
      })
      .catch(async (error: unknown) => {
        // Without transactions the address this call wrote is changed already: put it back, so
        // that a retry finds the account. Any other one at that address is another call's work.
        // It stays remembered as used: the removed account did have it.
        if (written && !unitsAreAtomic(isReplicaSet()))
          await users
            .releaseRemovedAddress(orgId, id, releasedAddress(id), email)
            .catch(() => null);
        throw error;
      });
    // An invite may restore the account meanwhile: its credentials go only
    // with an account that was still removed when it gave the address up.
    if (released) await getCredentialRepository().deleteForUser(id, email);
  }
}
