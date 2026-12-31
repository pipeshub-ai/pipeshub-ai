/**
 * Used-address repository: the addresses an account of the organisation once had and gave up (removed, erased, or moved to
 * another address). Whoever takes one is put on hold (`user/push-hold.ts`). The rows outlive the accounts, so they hold
 * a keyed hash and never the address.
 *
 * MongoDB also remembers whose an address was when a custom source first asked for it: a release without holds removes and erases an
 * account without noting its address, and then this row alone tells that whoever has the address now is somebody else.
 */
import { createHmac } from 'crypto';
import type { Tx } from '../uow';

/** What `trim` takes off, for a query: an account's address is stored as it came, also with one of these around it. */
export const BLANKS =
  '\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff';

/** The form addresses are compared in. */
export const normalisedAddress = (address: string): string =>
  address.trim().toLowerCase();

/**
 * Keyed by the organisation's id, not by the deployment's secret: the secret can be rotated and the rows cannot be
 * hashed again (the address is not stored), so every address would look new after a rotation. The same on both stores,
 * so a move between them keeps the rows. It hides addresses from a reader of the rows; it does not stop somebody who
 * tries a guessed address.
 */
export const hashUsedAddress = (orgId: string, address: string): string =>
  createHmac('sha256', orgId).update(normalisedAddress(address)).digest('hex');

export interface UsedAddressRepository {
  /** Remembers the addresses; one that is remembered already stays as it is. */
  note(orgId: string, addresses: string[], tx?: Tx): Promise<void>;
  /**
   * Of these addresses, the ones used before, as `normalisedAddress` writes them: given up, or first asked for as the address of an
   * account that `holders` (the account of each address now) does not name for it.
   */
  usedAmong(
    orgId: string,
    addresses: string[],
    tx?: Tx,
    holders?: ReadonlyMap<string, string>,
  ): Promise<string[]>;
  /** Remembers whose each address is, before a source gives that account something. The first account stays. PostgreSQL: a trigger notes what is given up. */
  noteHolders(
    orgId: string,
    holders: ReadonlyMap<string, string>,
  ): Promise<void>;
  /** The addresses of accounts that do not exist any more, or have another one now, become used ones. */
  noteErased(orgId: string): Promise<void>;
}

/** The addresses by hash, for turning found hashes back into the addresses asked about. An old row may have no address. */
export const byHash = (
  orgId: string,
  addresses: Array<string | undefined>,
): Map<string, string> =>
  new Map(
    addresses.flatMap((a) =>
      a ? [[hashUsedAddress(orgId, a), normalisedAddress(a)]] : [],
    ),
  );
