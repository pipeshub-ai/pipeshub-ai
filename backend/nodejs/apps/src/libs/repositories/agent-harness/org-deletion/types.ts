import type { OwnedForHandover } from '../../conversation/types';
import type { Tx } from '../../uow';

/**
 * The reads and writes a person's deletion (CLEANUP-G2) and deactivation make on the platform's own user and
 * conversation data. Ids arrive as strings; a malformed one finds nothing.
 */
export interface OrgDeletionData {
  /** The org's earliest active admin other than `except`, by account age then id; null when there is none. */
  earliestActiveAdmin(
    orgId: string,
    except: string,
    tx?: Tx,
  ): Promise<string | null>;
  /** A member's account turned off (deactivation) or back on. */
  setAccountDisabled(
    orgId: string,
    userId: string,
    disabled: boolean,
  ): Promise<void>;
  /**
   * A user's own live conversations; `shared` when someone else holds a share of it. In `tx`, no share of one of them
   * commits between this read and the transaction's writes to it.
   */
  ownedConversations(
    orgId: string,
    userId: string,
    tx?: Tx,
  ): Promise<OwnedForHandover[]>;
  /**
   * The user's conversations among `sessionIds` become `to`'s (owner and initiator), and `to` no longer holds a share
   * of them, in `tx`; the ids this call moved (one another call moved first is not among them).
   */
  transferConversations(
    orgId: string,
    fromUserId: string,
    sessionIds: readonly string[],
    toUserId: string,
    tx: Tx,
  ): Promise<string[]>;
  /** The conversations are marked deleted, their erasure asked for at `now`, in `tx`. */
  markConversationsErased(
    orgId: string,
    sessionIds: readonly string[],
    now: number,
    tx: Tx,
  ): Promise<void>;
}
