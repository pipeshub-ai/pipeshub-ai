/** Rows read on MongoDB, naming whose they are where they don't say it themselves. */
import { asOfItsOwner, type HandedChat } from '../chat-files';
import { handedOverChats, turnWriters } from './mongo';
import { asItsWriters, asksItsTurn } from './turn-writer';

/**
 * `rows` as their turn (`asksItsTurn`) and `asOfItsOwner` name them, each read with its `sessionId`, `seq` and
 * `messageType` and the names it stores.
 */
export async function withTheirOwners<T extends object>(
  rows: readonly T[],
  orgId: unknown,
  opts: {
    session?: Parameters<typeof handedOverChats>[2];
    withSender?: boolean;
  } = {},
): Promise<T[]> {
  const chatOf = (row: T): string =>
    String((row as { sessionId?: unknown }).sessionId);
  const chats = await handedOverChats(rows.map(chatOf), orgId, opts.session);
  const writers = await turnWriters(
    rows.filter(asksItsTurn) as Array<{ sessionId: unknown; seq: number }>,
    orgId,
    chats,
    opts.session,
  );
  return rows.map((row) =>
    asOfItsOwner(
      asItsWriters(row, writers.get(row), opts.withSender),
      chats.get(chatOf(row)),
      opts.withSender,
    ),
  );
}

/**
 * `rows` as a search of `ownerId`'s own words may find them: without those that name no one and are someone else's by
 * their turn's question, or nobody's. Each is read as for `withTheirOwners`; `chats` are those that were handed over.
 */
export async function withoutOthersTurns<
  T extends { sessionId: unknown; seq: number },
>(
  rows: readonly T[],
  ownerId: unknown,
  orgId: unknown,
  chats: ReadonlyMap<string, HandedChat>,
): Promise<T[]> {
  const writers = await turnWriters(rows.filter(asksItsTurn), orgId, chats);
  return rows.filter(
    (row) => (writers.get(row) ?? String(ownerId)) === String(ownerId),
  );
}
