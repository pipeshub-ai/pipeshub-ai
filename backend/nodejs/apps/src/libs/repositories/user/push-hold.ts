/**
 * The hold that keeps a custom source from giving access to the wrong person. A source names people by address, and an
 * address can pass to somebody else: after a removal, a suspension or a change of address. Such an account is on hold:
 * it gets nothing new from custom sources until an administrator confirms whose it is.
 *
 * Stored on the account: the hold; the life, a random value that is new each time a removal makes the hold full; and the
 * closed life, the life the graph was last closed for. A removed account is switched on only when both lives are equal.
 *
 * MongoDB also stores the address the hold was decided for (`pushAddress`). A release without holds makes accounts and changes addresses
 * without it, and there is no trigger to do its part there, so a hold counts only while that address is still the account's own.
 */
import { randomUUID } from 'crypto';

/** Written with a new account or address, before the address is looked up. */
export const HOLD_UNCHECKED = 'unchecked';
/** Lifted only by a confirmation. */
export const HOLD_FULL = 'full';
/** Suspended by the directory that knows the person as `<id>`: `directory:<source>:<id>`. */
const DIRECTORY = 'directory:';
/** The same, and the address changed since. */
const DIRECTORY_MOVED = 'directory-moved:';

export type StoredHold = string | null | undefined;

/** A removed account and the life the graph has to be closed for before it may come back. */
export interface AccountToClose {
  id: string;
  life: string;
}

/** What `UserRepository.holdChanged` left. */
export interface ChangedAccount {
  id: string;
  life: string | null;
  state: 'on' | 'off' | 'gone' | 'changing';
}

/** Who has an address now. */
export interface AddressHolder {
  /** In lower case. */
  address: string;
  accountId: string;
  hold: string | null;
  life: string | null;
  switchedOff: boolean;
}

export const newLife = (): string => randomUUID();

/** A stored account that is on though the graph was not closed for its last life: an older release restored it. */
export const backWithoutClosing = (d: Record<string, unknown>): boolean =>
  d.isDeleted !== true &&
  d.isDisabled !== true &&
  (d.pushLife ?? null) !== (d.pushClosedLife ?? null);

/** `backWithoutClosing` as a MongoDB filter. */
export const BACK_WITHOUT_CLOSING = {
  isDeleted: { $ne: true },
  isDisabled: { $ne: true },
  $expr: {
    $ne: [
      { $ifNull: ['$pushLife', null] },
      { $ifNull: ['$pushClosedLife', null] },
    ],
  },
};

/** Whether the account gets nothing new. A directory's own suspension does not count while its address is the same. */
export const isOnHold = (hold: StoredHold): boolean =>
  !!hold && !hold.startsWith(DIRECTORY);

/** A change of address never lowers a hold; `unchecked` is to be looked up next. */
export function holdAfterAddressChange(hold: StoredHold): string {
  if (hold === HOLD_FULL || hold?.startsWith(DIRECTORY_MOVED)) return hold;
  if (hold?.startsWith(DIRECTORY))
    return DIRECTORY_MOVED + hold.slice(DIRECTORY.length);
  return HOLD_UNCHECKED;
}

const lower = (v: unknown): string | null =>
  typeof v === 'string' ? v.toLowerCase() : null;

/** Whether a release without holds made this stored account or changed its address (MongoDB). */
export const decidedForAnother = (d: Record<string, unknown>): boolean =>
  d.kind !== 'service' && lower(d.pushAddress) !== lower(d.email);

/** The one way to read the hold of an account stored in MongoDB. */
export const holdOf = (d: Record<string, unknown>): StoredHold =>
  decidedForAnother(d)
    ? holdAfterAddressChange(d.pushHold as StoredHold)
    : (d.pushHold as StoredHold);

/** The hold a directory's suspension leaves. Anything but a directory hold also needs a new life. */
export const holdAfterDirectorySuspension = (
  hold: StoredHold,
  source: string,
  id: string | undefined,
): string => (!hold && id ? `${DIRECTORY}${source}:${id}` : HOLD_FULL);

/**
 * The hold after the directory that suspended the account answers with the person under the same id: none, or
 * `unchecked` (look the address up) when it changed meanwhile. `full`: not its own return, so the account comes back
 * as from any other removal.
 */
export function holdAfterDirectoryReturn(
  hold: StoredHold,
  source: string,
  id: string,
): string | null {
  if (id !== '' && hold === `${DIRECTORY}${source}:${id}`) return null;
  if (id !== '' && hold === `${DIRECTORY_MOVED}${source}:${id}`)
    return HOLD_UNCHECKED;
  return HOLD_FULL;
}

/** Only the repositories write these; a caller's value is dropped. */
export function withoutPushFields<T extends Record<string, unknown>>(
  fields: T,
): T {
  const {
    pushHold: _hold,
    pushLife: _life,
    pushClosedLife: _closed,
    pushAddress: _address,
    ...rest
  } = fields;
  return rest as unknown as T;
}
