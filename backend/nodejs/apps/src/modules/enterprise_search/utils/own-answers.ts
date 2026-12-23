import { createHash } from 'node:crypto';
import type { AppConfig } from '../../tokens_manager/config/config';
import { getConversationRepository } from '../../../libs/repositories/conversation';
import type { SenderHistoryCheck } from '../../agent-harness/application/sender-history';
import { historySender } from '../../agent-harness/domain/session-audience';
import {
  withSourcesLeft,
  type SourcesGiven,
} from '../../agent-harness/domain/sources-given';
import { rowAuthorOf } from '../services/conversation/privacy/visibility';
import type { IMessage } from '../types/conversation.interfaces';
import { answersOnlyTurns } from './earlier-turns';
import { formatPreviousConversations, getMessages } from './utils';
import {
  ANSWER_LOST,
  leftOutOfHistory,
  newReadable,
  redactMessagesFor,
  sourcesGivenBy,
  viewerOf,
  type ViewerMessage,
} from './viewer-redaction';

/**
 * What the agent harness asks of the conversation module about a person's own answers: which earlier ones a new turn's
 * model may be given, by the verdict their chat shows them.
 */

type Row = IMessage & {
  _id?: unknown;
  seq: number;
  answerHidden?: unknown;
};

/** A turn waits this long for the check of its history; what it could not check by then is left out. */
const HISTORY_CHECK_MS = 5000;

const isAnswer = (row: Row): boolean =>
  row.messageType === 'bot_response' || row.messageType === 'error';

const isHidden = (row: Row): boolean =>
  row.answerHidden !== undefined && row.answerHidden !== null;

/** An answer left out: that it was given, and when, never what it said, cited or returned. */
const leftOut = (row: Row): Row =>
  ({
    _id: row._id,
    seq: row.seq,
    messageType: row.messageType,
    createdAt: row.createdAt,
    content: '',
    answerHidden: ANSWER_LOST,
  }) as Row;

/**
 * What a new turn's model is given of the chat's earlier turns (`SenderHistoryCheck`). While its sender can open every
 * source of their earlier answers it gets them all, and the turn is an ordinary one.
 *
 * Once they can't, an answer the chat hides from them is left out, and so is one whose run read a lost one, whether it
 * cites it or not. An answer that stays goes as its text only, since what its tools returned may hold a source that is
 * left out. The turn a regeneration leaves counts too: an engine's state would still hold it. An answer that can't say
 * all it read is no loss: its own results stay out of the history (`asHistory`), and the turn is an ordinary one.
 * What a service agent read is the agent's, not the sender's to have lost. Another participant's turns go as stubs. A
 * record that was deleted and removed everywhere leaves nothing out.
 */
export const senderHistoryCheck =
  (appConfig: () => AppConfig): SenderHistoryCheck =>
  async ({ orgId, actorId, sessionId, agentKey, leaving }) => {
    const repo = getConversationRepository();
    const [session, stored] = await Promise.all([
      repo.findHarnessSession(sessionId, orgId),
      getMessages(sessionId, {
        orgId,
        populateCitations: true,
        withLabels: true,
      }) as Promise<Row[]>,
    ]);
    // Not a chat of this org: the store refuses the turn.
    if (session === null) return null;
    const ownerId = String(session.session.userId);
    const authorOf = (row: Row): string =>
      row.senderId != null
        ? String(row.senderId)
        : (rowAuthorOf(row, ownerId) ?? ownerId);
    const isOwn = (row: Row): boolean => authorOf(row) === actorId;
    if (!stored.some(isAnswer))
      return { given: { recordIds: [], complete: true } };

    const viewer = viewerOf(actorId, orgId);
    const known = newReadable();
    known.deadline = Date.now() + HISTORY_CHECK_MS;
    const agentChat = agentKey !== undefined;
    const judged = (await redactMessagesFor(
      appConfig(),
      viewer,
      stored as unknown as ViewerMessage[],
      (message) => authorOf(message as unknown as Row),
      {
        known,
        timeoutMs: HISTORY_CHECK_MS,
        whole: true,
        ...(agentChat && { agentChat }),
      },
    )) as unknown as Row[];

    const cut = await leftOutOfHistory(
      appConfig(),
      viewer,
      stored as unknown as ViewerMessage[],
      {
        isOwn: (_message, i) => isOwn(stored[i] as Row),
        isHidden: (_message, i) => {
          const seen = judged[i];
          return seen === undefined || isHidden(seen);
        },
        known,
        timeoutMs: HISTORY_CHECK_MS,
      },
    );

    const hidden: string[] = [];
    const shown = new Map<Row, Row>();
    stored.forEach((row, i) => {
      const seen = judged[i];
      if (!isOwn(row)) {
        if (seen !== undefined && !isHidden(seen) && !cut.answers.has(i))
          shown.set(row, seen);
        return;
      }
      const view =
        seen === undefined || isHidden(seen) || cut.answers.has(i)
          ? leftOut(row)
          : seen;
      if (isAnswer(row) && isHidden(view)) hidden.push(String(row._id));
      shown.set(row, view);
    });
    const givenBy = (rows: Row[]): Promise<SourcesGiven> =>
      sourcesGivenBy(
        viewer,
        stored,
        rows.flatMap((row) => shown.get(row) ?? []),
        { ownerId, ...(agentChat && { agentChat }) },
      );
    const rows = beforeTurnOf(stored, leaving);
    if (!cut.textOnly) {
      const given = await givenBy(rows);
      return {
        given:
          rows.length === stored.length
            ? given
            : withSourcesLeft(given, await givenBy(stored.slice(rows.length))),
      };
    }

    // The sender's own rows name no sender, so they are kept; everyone else's name theirs, and become stubs.
    const turns = formatPreviousConversations(
      rows.map((row) => ({
        ...(isOwn(row) ? (shown.get(row) ?? leftOut(row)) : row),
        senderId: isOwn(row) ? undefined : authorOf(row),
      })) as unknown as IMessage[],
    );
    const ownTurns = answersOnlyTurns(
      JSON.parse(JSON.stringify(turns)) as Array<Record<string, unknown>>,
    );
    return {
      withheld: {
        turns:
          actorId === ownerId
            ? ownTurns
            : ownTurns.map((turn) => ({
                ...turn,
                sender: historySender(actorId),
              })),
        key: createHash('sha256')
          .update(JSON.stringify([[...cut.lost].sort(), hidden.sort()]))
          .digest('hex')
          .slice(0, 32),
      },
      given: await givenBy(rows.filter(isOwn)),
    };
  };

/** The rows before the turn that `leaving`, its answer, belongs to; every row when it is absent or not in the chat. */
function beforeTurnOf(rows: Row[], leaving: string | undefined): Row[] {
  if (leaving === undefined) return rows;
  const at = rows.findIndex((row) => String(row._id) === leaving);
  if (at === -1) return rows;
  let from = at;
  while (from > 0 && rows[from]?.messageType !== 'user_query') from -= 1;
  return rows.slice(0, from);
}
