/** Rows read on MongoDB, naming whose they are where they don't say it themselves. */
import { asOfItsOwner } from '../chat-files';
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
