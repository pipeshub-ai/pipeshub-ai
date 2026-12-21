import type { QueryFilter } from 'mongoose';
import { ChatSession } from '../../../../../modules/enterprise_search/schema/chat.session.schema';
import type { IChatSessionDocument } from '../../../../../modules/enterprise_search/types/conversation.interfaces';

/**
 * A page of the shared section (`filter`), newest first, and how many chats it holds. The ids of the whole section are
 * read first, through the caller's own chats and share rows: those are a person's few, while a read in list order would
 * walk past every chat of the project they are not in. The page's rows then come by id.
 */
export async function readSharedSection(
  filter: QueryFilter<IChatSessionDocument>,
  page: { skip: number; limit: number; select: string },
): Promise<{ rows: object[]; total: number }> {
  const all = (
    await ChatSession.find(filter, { lastActivityAt: 1 }).lean().exec()
  )
    .map((row) => ({ id: row._id, at: Number(row.lastActivityAt ?? 0) }))
    .sort((a, b) => b.at - a.at || (String(a.id) < String(b.id) ? 1 : -1));
  const ids = all
    .slice(page.skip, page.limit > 0 ? page.skip + page.limit : undefined)
    .map((row) => row.id);
  if (ids.length === 0) return { rows: [], total: all.length };
  const found = await ChatSession.find(
    { $and: [{ _id: { $in: ids } }, filter] },
    null,
    { hint: { _id: 1 } },
  )
    .select(page.select)
    .lean()
    .exec();
  const byId = new Map(found.map((row) => [String(row._id), row]));
  return {
    rows: ids.flatMap((id) => byId.get(String(id)) ?? []),
    total: all.length,
  };
}
