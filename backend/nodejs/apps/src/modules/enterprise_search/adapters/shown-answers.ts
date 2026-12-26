import { getConversationRepository } from '../../../libs/repositories/conversation';
import type { ShownAnswers } from '../../agent-harness/ports/session-forks';
import type { AppConfig } from '../../tokens_manager/config/config';
import {
  ANSWER_UNCONFIRMED,
  redactConversationFor,
  viewerOf,
} from '../utils/viewer-redaction';

/**
 * The answers of a chat as its page has them for a person, by the page's own decision (`redactConversationFor`), for a
 * copy of it. The rows are read whole, as a fetch of the chat reads them: an answer is judged with its question and by
 * all it was given.
 */
export const answersShownTo =
  (appConfig: () => AppConfig): ShownAnswers =>
  async ({ orgId, sessionId, actorId }) => {
    const repository = getConversationRepository();
    const [found, rows] = await Promise.all([
      repository.findHarnessSession(sessionId, orgId),
      repository.listMessages(sessionId, {
        orgId,
        withCitations: true,
        withLabels: true,
      }),
    ]);
    const shown = new Set<string>();
    const unconfirmed = new Set<string>();
    if (found === null) return { shown, unconfirmed };
    const { messages } = await redactConversationFor(
      appConfig(),
      viewerOf(actorId, orgId),
      {
        ...found.session,
        _id: sessionId,
        messages: rows.map((row) => row.dto as object),
      },
    );
    for (const row of messages as Array<{
      _id?: unknown;
      messageType?: unknown;
      answerHidden?: { reason?: unknown } | null;
    }>) {
      if (row.messageType !== 'bot_response') continue;
      if (row.answerHidden == null) shown.add(String(row._id));
      else if (row.answerHidden.reason === ANSWER_UNCONFIRMED.reason)
        unconfirmed.add(String(row._id));
    }
    return { shown, unconfirmed };
  };
