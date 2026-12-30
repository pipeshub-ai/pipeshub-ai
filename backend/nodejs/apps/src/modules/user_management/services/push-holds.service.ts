/**
 * The accounts on hold that an administrator can confirm, by address, and the confirmation itself. A custom source shows
 * them for the addresses it waits for. Only a full hold of a switched-on account can be confirmed: the other holds end
 * by themselves, or with the account's return.
 */
import { createHash } from 'crypto';
import { getUserRepository } from '../../../libs/repositories/user';
import { normalisedAddress } from '../../../libs/repositories/used-address/types';
import {
  HOLD_FULL,
  HOLD_UNCHECKED,
  isOnHold,
  type AddressHolder,
} from '../../../libs/repositories/user/push-hold';
import {
  changingAccounts,
  requireChangesLooked,
} from './older-changes.service';
import { settled } from './push-addresses.service';

export interface Hold {
  /** Exactly as it was asked. */
  address: string;
  /** What the administrator saw: the confirmation is refused once the address is another account's, or another life. */
  seen: string;
}

export interface Confirmation {
  /** The account to open, or null: nothing was confirmed. */
  accountId: string | null;
  lifted: boolean;
  /**
   * To be confirmed again in a moment: the graph is still being closed for the account, or this call was the first to
   * look the account up, and whoever confirmed has not seen what it found.
   */
  checking?: true;
}

const seenOf = (orgId: string, h: AddressHolder): string =>
  createHash('sha256')
    .update(`${orgId}\0${h.accountId}\0${h.life ?? ''}\0${h.address}`)
    .digest('base64url');

export async function listHolds(
  orgId: string,
  asked: string[],
): Promise<Hold[]> {
  const holders = new Map(
    (await settled(orgId, [...new Set(asked.map(normalisedAddress))]))
      .filter((h) => h.hold === HOLD_FULL && !h.switchedOff)
      .map((h) => [h.address, h]),
  );
  return asked.flatMap((address) => {
    const holder = holders.get(normalisedAddress(address));
    return holder ? [{ address, seen: seenOf(orgId, holder) }] : [];
  });
}

/** Repeatable: for the account that was seen and is off hold already it answers that account, with `lifted` false. */
export async function confirmHold(
  orgId: string,
  address: string,
  seen: string,
): Promise<Confirmation> {
  const refused: Confirmation = { accountId: null, lifted: false };
  await requireChangesLooked(orgId);
  const users = getUserRepository();
  const changing = await changingAccounts(orgId);
  const find = async (): Promise<AddressHolder | undefined> => {
    const [holder] = await settled(orgId, [normalisedAddress(address)]);
    return holder && !holder.switchedOff && seenOf(orgId, holder) === seen
      ? holder
      : undefined;
  };
  // Looked up only now: whoever confirmed has not seen the outcome, so nothing is lifted by the same call.
  const unchecked = (
    await users.findHolders(orgId, [normalisedAddress(address)])
  ).some((h) => h.hold === HOLD_UNCHECKED && !h.switchedOff);
  let holder = await find();
  if (holder && unchecked) return { ...refused, checking: true };
  if (holder && changing.has(holder.accountId))
    return { ...refused, checking: true };
  if (holder?.hold === HOLD_FULL) {
    if (await users.liftHold(orgId, holder.accountId, address, holder.life))
      return { accountId: holder.accountId, lifted: true };
    // Another confirmation, or a change of the account, got there first.
    holder = await find();
    // Neither: the graph is not closed for its last life, and what it could open before would be open again.
    if (holder?.hold === HOLD_FULL) return { ...refused, checking: true };
  }
  return holder && !isOnHold(holder.hold)
    ? { accountId: holder.accountId, lifted: false }
    : refused;
}
