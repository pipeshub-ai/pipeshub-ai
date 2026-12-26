/** Rows read on MongoDB, naming whose they are where their chat was handed over. */
import { asOfItsOwner } from '../chat-files';
import { handedOverChats } from './mongo';

/** `rows` as `asOfItsOwner` names them, each read with its `sessionId` and `seq`. */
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
  return chats.size === 0
    ? [...rows]
    : rows.map((row) =>
        asOfItsOwner(row, chats.get(chatOf(row)), opts.withSender),
      );
}
