import { Types } from 'mongoose';
import { ChatSession } from '../../../../modules/enterprise_search/schema/chat.session.schema';
import { Users } from '../../../../modules/user_management/schema/users.schema';
import {
  asMongoSession,
  asMongoTx,
  type StoreSession,
} from '../durable-transaction/mongo';
import { getConversationRepository } from '../../conversation';

/**
 * The reads and writes a person's deletion (CLEANUP-G2) and deactivation make on the platform's own user and
 * conversation collections.
 */

/** The org's earliest active admin other than `except`, by account age then id; null when there is none. */
export async function earliestActiveAdmin(
  orgId: string,
  except: string,
  tx?: StoreSession,
): Promise<string | null> {
  const admin = await Users.findOne(
    {
      orgId: new Types.ObjectId(orgId),
      _id: { $ne: new Types.ObjectId(except) },
      role: 'admin',
      isDeleted: false,
      isDisabled: { $ne: true },
      kind: { $ne: 'service' },
    },
    null,
    { session: asMongoSession(tx) },
  )
    .sort({ createdAt: 1, _id: 1 })
    .select('_id')
    .read('primary')
    .lean();
  return admin === null ? null : String(admin._id);
}

/** A member's account turned off (deactivation) or back on; the sessions it issued end by the activity recorded first. */
export async function setAccountDisabled(
  orgId: string,
  userId: string,
  disabled: boolean,
): Promise<void> {
  await Users.updateOne(
    { _id: new Types.ObjectId(userId), orgId: new Types.ObjectId(orgId) },
    { $set: { isDisabled: disabled } },
  );
}

const OWNED_BATCH = 10_000;

/**
 * A user's own live conversations; `shared` when someone else holds a share of it. In `tx`, a share that commits after
 * this read conflicts with the transaction's write to the same conversation, and the transaction runs again.
 */
export async function ownedConversations(
  orgId: string,
  userId: string,
  tx?: StoreSession,
): Promise<Array<{ sessionId: string; shared: boolean }>> {
  const owned = await ChatSession.find(
    {
      orgId: new Types.ObjectId(orgId),
      userId: new Types.ObjectId(userId),
      isDeleted: { $ne: true },
    },
    { _id: 1, isShared: 1, sharedWith: 1 },
    { session: asMongoSession(tx) },
  )
    // The whole list is read, so one reply rather than the driver's default first batch of 101 and a getMore.
    .batchSize(OWNED_BATCH)
    .read('primary')
    .lean();
  return owned.map((session) => ({
    sessionId: String(session._id),
    shared: session.isShared === true && (session.sharedWith ?? []).length > 0,
  }));
}

/** Ids per write: one statement's filter stays well inside a command's size, whatever the person owns. */
const WRITE_CHUNK = 1_000;

const chunksOf = (ids: readonly string[]): string[][] =>
  Array.from({ length: Math.ceil(ids.length / WRITE_CHUNK) }, (_, index) =>
    ids.slice(index * WRITE_CHUNK, (index + 1) * WRITE_CHUNK),
  );

/**
 * The user's conversations among `sessionIds` become `to`'s (owner and initiator), and `to` no longer holds a share of
 * them, in `tx`, through the repository, as on PostgreSQL, so each hand-over's change row is written with it; the
 * ids moved. A transfer of one of them that commits first fails this transaction's write, and its retry reads again.
 */
export async function transferConversations(
  orgId: string,
  fromUserId: string,
  sessionIds: readonly string[],
  toUserId: string,
  txHandle: StoreSession,
): Promise<string[]> {
  const tx = asMongoTx(txHandle);
  const moved: string[] = [];
  for (const ids of chunksOf(sessionIds)) {
    moved.push(
      ...(await getConversationRepository().transferOwners(
        orgId,
        ids,
        fromUserId,
        toUserId,
        tx,
      )),
    );
  }
  return moved;
}

/** The conversations are marked deleted, their erasure asked for at `now` unless already asked, in `tx`. */
export async function markConversationsErased(
  orgId: string,
  sessionIds: readonly string[],
  now: number,
  txHandle: StoreSession,
): Promise<void> {
  const tx = asMongoTx(txHandle);
  for (const ids of chunksOf(sessionIds)) {
    await getConversationRepository().markDeletedForErasure(
      orgId,
      ids,
      now,
      tx,
    );
  }
}
