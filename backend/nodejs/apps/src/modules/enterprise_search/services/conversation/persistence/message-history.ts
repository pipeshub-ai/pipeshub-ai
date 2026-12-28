import { getConversationRepository } from '../../../../../libs/repositories/conversation';
import type { Tx } from '../../../../../libs/repositories/uow';
import { IMessage } from '../../../types/conversation.interfaces';

export interface IConversationHistory {
  /**
   * Rows with `seq` below `seq`, oldest first: the history a turn is answered from. `withLabels` also reads each
   * row's `label`, which names records a reader may not see: for the history's label only, never for a response.
   * In a chat that was handed over, a row of an earlier owner names them as its sender, as a durable run's history does.
   * `fromSeq`: only from this place on, for a turn that is given no more of a long conversation.
   */
  historyBefore(
    sessionId: { toString(): string } | string,
    seq: number,
    opts?: {
      tx?: Tx | null;
      orgId?: string;
      withLabels?: boolean;
      fromSeq?: number;
    },
  ): Promise<IMessage[]>;
}

/** The history a turn is answered from, read through the conversation repository. */
export class RepositoryConversationHistory implements IConversationHistory {
  async historyBefore(
    sessionId: { toString(): string } | string,
    seq: number,
    opts: {
      tx?: Tx | null;
      orgId?: string;
      withLabels?: boolean;
      fromSeq?: number;
    } = {},
  ): Promise<IMessage[]> {
    const repo = getConversationRepository();
    const orgId = opts.orgId ?? (await repo.findById(String(sessionId)))?.orgId;
    if (orgId === undefined) return [];
    const rows = await repo.listMessages(
      String(sessionId),
      {
        orgId,
        ...(opts.fromSeq !== undefined && { afterSeq: opts.fromSeq - 1 }),
        maxSeq: seq - 1,
        withLabels: opts.withLabels === true,
        withSenders: true,
      },
      opts.tx ?? undefined,
    );
    return rows.map((row) => row.dto as unknown as IMessage);
  }
}
