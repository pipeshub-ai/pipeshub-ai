import { getConversationRepository } from '../../../libs/repositories/conversation';
import type { MatchingAnswer } from '../../../libs/repositories/conversation/types';
import { Logger } from '../../../libs/services/logger.service';
import type { AppConfig } from '../../tokens_manager/config/config';
import {
  readerView,
  rowAuthorOf,
  unlabelledAnswers,
  visibilityDeps,
  type Reader,
  type ReaderRow,
  type ReaderSession,
} from '../services/conversation/privacy/visibility';
import {
  beforeDeadline,
  newReadable,
  redactWithTurns,
  viewerOf,
  type Readable,
  type ViewerMessage,
} from './viewer-redaction';

const logger = Logger.getInstance({ service: 'chat-content-search' });

/**
 * How many matching answers a search checks: the caller's newest ones, and of one chat its newest few. A chat whose
 * newest matches are all closed does not match.
 */
export const SEARCHED_ANSWERS = { answers: 200, answersPerSession: 3 };
/** The whole check's time; an answer not checked by then does not match. */
const SEARCH_CHECK_MS = 2000;
/** Rows read before a matching answer, enough for most turns; the start of a longer one is read on its own. */
const TURN_ROWS = 6;
const CHATS_AT_ONCE = 20;

/**
 * Of the caller's own chats, those where the words searched stand in an answer as its page shows it to them now: each
 * matching answer goes through the page's own view (`readerView`) with its turn, and the words are looked for in what
 * comes back. An answer that is closed, cut or could not be checked in time does not match.
 */
export async function chatsShowingWords(
  who: { orgId: string; userId: string; identity?: unknown },
  escapedSearch: string,
  answers: readonly MatchingAnswer[],
): Promise<string[]> {
  if (answers.length === 0) return [];
  const { orgId, userId, identity } = who;
  const matched = new Set(answers.map((answer) => answer._id));
  const sessionIds = [...new Set(answers.map((answer) => answer.sessionId))];
  const reader: Reader = {
    userId,
    orgId,
    member: true,
    ...(identity !== undefined && { identity }),
  };
  const viewer = viewerOf(userId, orgId);
  const words = new RegExp(escapedSearch, 'iu');
  const known = newReadable();
  const deadline = Date.now() + SEARCH_CHECK_MS;
  known.deadline = deadline;
  const shown = new Set<string>();

  let unchecked = 0;

  const checkChat = async (
    session: ReaderSession | undefined,
    sessionId: string,
    turns: ReaderRow[],
  ): Promise<void> => {
    const rows = turns.filter((row) => matched.has(String(row._id)));
    if (session === undefined || rows.length === 0) return;
    const { rows: views } = await readerView(reader, session, rows, {
      member: true,
      ownerId: userId,
      known,
      perRecordFor: unlabelledAnswers,
      perRecordView: async <M extends object>(
        list: M[],
        settled: Readable,
        appConfig: AppConfig | undefined,
        chat: { agentChat: boolean },
      ) =>
        redactWithTurns(
          appConfig,
          viewer,
          list,
          (message: ViewerMessage) => rowAuthorOf(message as ReaderRow, userId),
          { known: settled, run: turns, sessionId, ...chat },
        ),
    });
    const holds = (view: {
      answerHidden?: unknown;
      absent?: unknown;
      content?: unknown;
    }): boolean =>
      view.answerHidden === undefined &&
      view.absent !== true &&
      typeof view.content === 'string' &&
      words.test(view.content);
    if (views.some(holds)) shown.add(sessionId);
  };

  const check = async (): Promise<void> => {
    const [stored, sessions] = await Promise.all([
      getConversationRepository().listMessagesOfSessions(sessionIds, {
        orgId,
        withCitations: true,
        places: answers.map(({ sessionId, seq }) => ({
          sessionId,
          fromSeq: seq - TURN_ROWS,
          toSeq: seq,
        })),
      }),
      visibilityDeps().chats(orgId, sessionIds),
    ]);
    const chats = [...stored].map(
      ([sessionId, rows]) =>
        [
          sessionId,
          rows.map(({ dto }) => dto as unknown as ReaderRow),
        ] as const,
    );
    // One access check for every chat: each chat's view then asks only for what this one did not settle.
    await visibilityDeps().perRecordView(
      reader,
      chats.flatMap(([, rows]) => rows),
      userId,
      { known, timeoutMs: SEARCH_CHECK_MS, leadUnknown: false },
    );
    const waiting = [...chats];
    await Promise.all(
      Array.from({ length: CHATS_AT_ONCE }, async () => {
        for (
          let next = waiting.shift();
          next !== undefined && Date.now() < deadline;
          next = waiting.shift()
        ) {
          const [sessionId, turns] = next;
          try {
            await checkChat(sessions.get(sessionId), sessionId, turns);
          } catch {
            unchecked += 1;
          }
        }
      }),
    );
  };
  try {
    await beforeDeadline(deadline, check());
  } catch (error) {
    logger.warn('Chat content search left out answers it could not check', {
      error: error instanceof Error ? error.message : String(error),
    });
  }
  if (unchecked > 0) {
    logger.warn('Chat content search left out chats it could not check', {
      chats: unchecked,
    });
  }
  return sessionIds.filter((id) => shown.has(id));
}
