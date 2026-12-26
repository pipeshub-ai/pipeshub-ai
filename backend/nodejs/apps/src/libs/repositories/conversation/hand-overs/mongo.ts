/**
 * The hand-overs of chats on MongoDB, for a read of their rows: no row says that it was an earlier owner's, the
 * session's hand-overs do (`HANDED_OVER`).
 */
import mongoose, { type ClientSession } from 'mongoose';
import { ChatSession } from '../../../../modules/enterprise_search/schema/chat.session.schema';
import type { IChatSessionDocument } from '../../../../modules/enterprise_search/types/conversation.interfaces';
import { asQueryFilter } from '../../../utils/mongo-filter';
import { HANDED_OVER, placesOfOthers, type HandedChat } from '../chat-files';

/** Of `sessionIds`, the chats that were handed over. */
export async function handedOverChats(
  sessionIds: readonly unknown[],
  orgId: unknown,
  session?: ClientSession | null,
): Promise<Map<string, HandedChat>> {
  const ids = [...new Set(sessionIds.map(String))].filter((id) =>
    mongoose.isValidObjectId(id),
  );
  if (ids.length === 0) return new Map();
  const field = `metadata.${HANDED_OVER}`;
  const chats = await ChatSession.find(
    asQueryFilter<IChatSessionDocument>({
      _id: { $in: ids },
      orgId,
      [field]: { $exists: true },
    }),
    { userId: 1, [field]: 1 },
  )
    .session(session ?? null)
    .lean<
      Array<{
        _id: unknown;
        userId: unknown;
        metadata?: Record<string, unknown> | null;
      }>
    >();
  return new Map(
    chats.map((chat) => [
      String(chat._id),
      {
        ownerId: String(chat.userId),
        handedOver: chat.metadata?.[HANDED_OVER],
      },
    ]),
  );
}

/**
 * The condition that a row of `chats`, read by their owner `owner`, is not an earlier owner's: it names `owner`, or names
 * no one and was written while the chat was theirs. Nothing when none was handed over.
 */
export function notAnEarlierOwners(
  owner: mongoose.Types.ObjectId,
  chats: ReadonlyMap<string, HandedChat>,
): Record<string, unknown> {
  const places = [...chats].flatMap(([id, chat]) => {
    const others = placesOfOthers(chat);
    return others.length === 0
      ? []
      : [{ sessionId: new mongoose.Types.ObjectId(id), others }];
  });
  if (places.length === 0) return {};
  return {
    $or: [
      { requestedBy: owner },
      { authorUserId: owner },
      { senderId: owner },
      { sessionId: { $nin: places.map((p) => p.sessionId) } },
      ...places.map(({ sessionId, others }) => ({
        sessionId,
        senderId: null,
        $nor: others.map((p) => ({ seq: { $gt: p.after, $lte: p.upTo } })),
      })),
    ],
  };
}
