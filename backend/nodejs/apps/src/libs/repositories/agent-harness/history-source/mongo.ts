import { asMongoTx } from '../durable-transaction/mongo';
import type { Tx } from '../../uow';
import type { ClientSession } from 'mongoose';
import type { IMessage } from '../../../../modules/enterprise_search/types/conversation.interfaces';
import {
  getMessages,
  historyTurns,
  sealedHistoryTurns,
} from '../../../../modules/enterprise_search/utils/utils';
import {
  resultsUnlisted,
  withoutToolResults,
} from '../../../../modules/enterprise_search/utils/viewer-redaction';
import { getConversationRepository } from '../../conversation';
import { ConversationRef } from '../../../../modules/agent-harness/ports/conversation-writer';
import { HistorySource } from '../../../../modules/agent-harness/ports/history-source';
import {
  AccountedConversation,
  ConversationHistory,
  extendLedger,
  HistoryLedger,
  HistoryMessage,
} from '../../../../modules/agent-harness/domain/session-import';
import {
  joinLabels,
  parseTurnLabel,
  type TurnLabel,
} from '../../../../modules/agent-harness/domain/turn-labels';

/**
 * A message as history: its `previousConversations` entries as they travel
 * (JSON), each sealed with its row and version as the legacy stream seals it,
 * so the ledger digests what a model is sent. An answer that can't say what its steps returned goes as its text
 * (`resultsUnlisted`).
 */
export const asHistory = (
  message: IMessage & { seq: number },
): HistoryMessage => {
  const unlisted = resultsUnlisted(message);
  return {
    ...asStored(unlisted ? withoutToolResults(message) : message),
    // As the message is: what its label says does not change with what is given of it.
    provenance: messageProvenance(message),
    ...(unlisted && { unlisted: true as const }),
  };
};

/** A message as the run that wrote it left it in the session's journal: with everything its steps returned. */
const asStored = (message: IMessage & { seq: number }): HistoryMessage => ({
  seq: message.seq,
  turns: JSON.parse(JSON.stringify(sealedHistoryTurns(message))) as Array<
    Record<string, unknown>
  >,
  provenance: messageProvenance(message),
});

/**
 * What reached a message's content, as the conversation knows it (UX2): a
 * user's own words and the files they attached; a durable answer's recorded
 * label. An answer legacy wrote recorded nothing of what its model read
 * (retrieved-but-uncited content, tool results), so it stays unknown.
 */
export function messageProvenance(message: IMessage): TurnLabel | null {
  if (message.messageType === 'user_query') {
    return parseTurnLabel({
      complete: true,
      sources: (message.attachments ?? []).map((attachment) => ({
        kind: 'attachment',
        recordId: attachment.recordId,
      })),
    });
  }
  if (message.messageType === 'bot_response')
    return parseTurnLabel(message.label);
  return null;
}

/**
 * What a conversation's messages read, joined (FG2): today's loop decides a follow-up turn's flow guard from it, as
 * a durable run does from its import's label. A message the model is sent nothing of adds nothing; one whose
 * provenance nobody recorded makes it unknown. The messages must be read `withLabels`.
 */
export const historyLabel = (messages: IMessage[]): TurnLabel =>
  joinLabels(
    messages
      .filter((message) => historyTurns(message).length > 0)
      .map(messageProvenance),
  );

interface LedgerRow {
  nextSeq?: number;
  harnessLedger?: HistoryLedger | null;
  /** The session's change counter; a session no write has stamped yet has none. */
  rev?: number;
}

/** The session's counter, ledger and change counter, read through the conversation repository. */
const ledgerRow = async (
  ref: ConversationRef,
  tx: Tx,
): Promise<LedgerRow | null> => {
  const row = await getConversationRepository().findHarnessSession(
    ref.sessionId,
    ref.orgId,
    {},
    tx,
  );
  return row === null
    ? null
    : {
        nextSeq: row.nextSeq,
        harnessLedger: row.harnessLedger ?? null,
        ...(row.session.rev !== undefined ? { rev: row.session.rev } : {}),
      };
};

const plainLedger = (ledger: HistoryLedger): HistoryLedger => ({
  seq: ledger.seq,
  digest: ledger.digest,
  ...(ledger.diverged === true ? { diverged: true } : {}),
});

/** What the harness accounts for in a session row read with `+nextSeq +harnessLedger` and its `rev`. */
export const accountedOf = (row: LedgerRow | null): AccountedConversation => ({
  lastSeq: row?.nextSeq ?? 0,
  ledger: row?.harnessLedger ? plainLedger(row.harnessLedger) : null,
  rev: row?.rev ?? 0,
});

export class HarnessHistorySource implements HistorySource<Tx> {
  async read(
    ref: ConversationRef,
    txHandle: Tx | ClientSession,
    accounted?: AccountedConversation,
  ): Promise<ConversationHistory> {
    const tx = asMongoTx(txHandle);
    const known = accounted ?? accountedOf(await ledgerRow(ref, tx));
    // UX2: the labels say what the imported history read; only the import's label is derived from them.
    const messages = (await getMessages(
      ref.sessionId,
      { orgId: ref.orgId, withLabels: true },
      tx,
    )) as Array<IMessage & { seq: number }>;
    return {
      messages: messages.map(asHistory),
      lastSeq: known.lastSeq,
      ledger: known.ledger,
    };
  }
}

/**
 * The ledger after the harness appended `written` to a session whose counter
 * stood at `nextSeq`: extended over them when nothing else wrote since the
 * harness last did, else marked diverged so the next durable run re-imports
 * the conversation as it is. Null: unchanged.
 */
export const accountedLedger = (
  ledger: HistoryLedger,
  nextSeq: number,
  written: HistoryMessage[],
): HistoryLedger | null => {
  const lastSeq = nextSeq + written.length;
  if (lastSeq === ledger.seq) return null;
  if (ledger.diverged === true || nextSeq !== ledger.seq) {
    return { ...ledger, diverged: true };
  }
  return extendLedger(ledger, written, lastSeq);
};

/** `accountedLedger` over rows as a read returns them: what the conversation repository's durable append calls. */
export const harnessLedgerAfter = (
  ledger: HistoryLedger,
  nextSeq: number,
  rows: ReadonlyArray<IMessage & { seq: number }>,
): HistoryLedger | null =>
  // As stored: an answer whose results are not to be given again then differs from what the next admission reads, which
  // replaces the journal's history once.
  accountedLedger(ledger, nextSeq, rows.map(asStored));
