/**
 * The hand-overs of chats on MongoDB, for a read of their rows: no row says that it was an earlier owner's, the
 * session's hand-overs do (`HANDED_OVER`).
 */
import mongoose, { type ClientSession } from 'mongoose';
import { ChatSession } from '../../../../modules/enterprise_search/schema/chat.session.schema';
import { ChatSessionMessage } from '../../../../modules/enterprise_search/schema/chat.session.message.schema';
import type {
  IChatSessionDocument,
  IChatSessionMessageDocument,
} from '../../../../modules/enterprise_search/types/conversation.interfaces';
import { asQueryFilter } from '../../../utils/mongo-filter';
import {
  HANDED_OVER,
  ownerStretches,
  placesOfOthers,
  type HandedChat,
} from '../chat-files';
import { NOBODY } from './turn-writer';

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

interface QuestionNames {
  sessionId: unknown;
  seq: number;
  senderId?: mongoose.Types.ObjectId | null;
  authorUserId?: mongoose.Types.ObjectId | null;
  requestedBy?: mongoose.Types.ObjectId | null;
}

/**
 * Whose each of `rows` is, which name no one (`asksItsTurn`); none for a row that is its chat owner's. `handed` are the
 * chats of the rows that were handed over.
 */
export async function turnWriters(
  rows: ReadonlyArray<{ sessionId: unknown; seq: number }>,
  orgId: unknown,
  handed: ReadonlyMap<string, HandedChat>,
  session?: ClientSession | null,
): Promise<Map<object, string>> {
  const writers = new Map<object, string>();
  if (rows.length === 0) return writers;
  const upTo = new Map<string, number>();
  for (const { sessionId, seq } of rows) {
    const chat = String(sessionId);
    upTo.set(chat, Math.max(seq, upTo.get(chat) ?? seq));
  }
  // One after the other: a transaction's reads can't run side by side.
  const questions = await ChatSessionMessage.find(
    asQueryFilter<IChatSessionMessageDocument>({
      orgId,
      messageType: 'user_query',
      $or: [...upTo].map(([sessionId, seq]) => ({
        sessionId: new mongoose.Types.ObjectId(sessionId),
        seq: { $lt: seq },
      })),
    }),
    { sessionId: 1, seq: 1, senderId: 1, authorUserId: 1, requestedBy: 1 },
  )
    .sort({ seq: -1 })
    .session(session ?? null)
    .lean<QuestionNames[]>();
  const unnamed: Array<{ sessionId: unknown }> = [];
  for (const row of rows) {
    const chat = String(row.sessionId);
    const asked = questions.find(
      (q) => q.seq < row.seq && String(q.sessionId) === chat,
    );
    const writer = asked?.senderId ?? asked?.authorUserId ?? asked?.requestedBy;
    if (writer != null) writers.set(row, String(writer));
    else unnamed.push(row);
  }
  if (unnamed.length === 0) return writers;
  const ids = [...new Set(unnamed.map((row) => String(row.sessionId)))];
  const chats = new Map([...handed].filter(([id]) => ids.includes(id)));
  const neverHanded = ids.filter((id) => !chats.has(id));
  if (neverHanded.length > 0) {
    const found = await ChatSession.find(
      asQueryFilter<IChatSessionDocument>({ _id: { $in: neverHanded }, orgId }),
      { userId: 1 },
    )
      .session(session ?? null)
      .lean<Array<{ _id: unknown; userId: unknown }>>();
    for (const { _id, userId } of found)
      chats.set(String(_id), {
        ownerId: String(userId),
        handedOver: undefined,
      });
  }
  if (chats.size === 0) return writers;
  const written = await ChatSessionMessage.distinct(
    'sessionId',
    asQueryFilter<IChatSessionMessageDocument>({
      orgId,
      $or: [...chats].flatMap(([id, chat]) =>
        ownerStretches(chat).flatMap(({ ownerId, after, upTo }) =>
          ['senderId', 'authorUserId', 'requestedBy'].map((name) => ({
            sessionId: new mongoose.Types.ObjectId(id),
            seq: { $gt: after, ...(upTo !== undefined && { $lte: upTo }) },
            [name]: { $nin: [null, new mongoose.Types.ObjectId(ownerId)] },
          })),
        ),
      ),
    }),
  ).session(session ?? null);
  const byOthers = new Set((written as unknown[]).map(String));
  for (const row of unnamed)
    if (byOthers.has(String(row.sessionId))) writers.set(row, NOBODY);
  return writers;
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
