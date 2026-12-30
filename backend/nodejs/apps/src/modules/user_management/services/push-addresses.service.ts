/**
 * Who has each address a custom source names, and may anything be given to them (`libs/repositories/user/push-hold.ts`).
 * The connectors service asks before it writes access, and again when it opens a person's node or passes over waiting
 * entries.
 */
import { getUsedAddressRepository } from '../../../libs/repositories/used-address';
import { normalisedAddress } from '../../../libs/repositories/used-address/types';
import { getUserRepository } from '../../../libs/repositories/user';
import {
  HOLD_UNCHECKED,
  isOnHold,
  type AddressHolder,
} from '../../../libs/repositories/user/push-hold';
import { Logger } from '../../../libs/services/logger.service';
import {
  changingAccounts,
  noteCustomSource,
  requireChangesLooked,
} from './older-changes.service';

/** The most addresses one request may name. */
export const ADDRESS_BATCH = 500;

export interface AddressAnswer {
  /** Exactly as it was asked: the asker may lower fewer letters than the stores do. */
  address: string;
  accountId: string | null;
  life: string | null;
  onHold: boolean;
  usedBefore: boolean;
}

/** An account whose lookup failed when it was written is looked up here, the first time a source names it. */
export async function settled(
  orgId: string,
  addresses: string[],
): Promise<AddressHolder[]> {
  const users = getUserRepository();
  const holders = await users.findHolders(orgId, addresses);
  // One created switched off stays `unchecked` until it is first switched on.
  const unchecked = holders.filter(
    (h) => h.hold === HOLD_UNCHECKED && !h.switchedOff,
  );
  if (unchecked.length === 0) return holders;
  try {
    await users.settleHolds(
      orgId,
      unchecked.map((h) => h.accountId),
    );
  } catch (error) {
    Logger.getInstance().error(
      'user.hold_lookup_failed: these accounts get nothing from custom sources until their address can be looked up',
      {
        orgId,
        accountIds: unchecked.map((h) => h.accountId),
        error: error instanceof Error ? error.message : String(error),
      },
    );
    throw error;
  }
  return users.findHolders(orgId, addresses);
}

export async function answerAddresses(
  orgId: string,
  asked: string[],
): Promise<AddressAnswer[]> {
  await requireChangesLooked(orgId);
  // A source asks before its first grant and before a door opens, so from here on every return closes the graph
  // (`account-return.service.ts`), however the source was made.
  await noteCustomSource(orgId);
  const changing = await changingAccounts(orgId);
  const addresses = [...new Set(asked.map(normalisedAddress))];
  // The accounts first: a removal notes the address before it frees it, so what is missed here is found below.
  const holders = new Map(
    (await settled(orgId, addresses)).map((h) => [h.address, h]),
  );
  const accounts = new Map(
    [...holders].map(([address, h]) => [address, h.accountId]),
  );
  const usedAddresses = getUsedAddressRepository();
  const used = new Set([
    ...(await usedAddresses.usedAmong(orgId, addresses, undefined, accounts)),
    ...(await getUserRepository().givenUpAmong(orgId, addresses)),
  ]);
  await usedAddresses.noteHolders(orgId, accounts);
  return asked.map((address) => {
    const holder = holders.get(normalisedAddress(address));
    return {
      address,
      accountId: holder?.accountId ?? null,
      life: holder?.life ?? null,
      onHold: isOnHold(holder?.hold) || changing.has(holder?.accountId ?? ''),
      usedBefore: used.has(normalisedAddress(address)),
    };
  });
}
