import { getConversationRepository } from '../../../libs/repositories/conversation';
import type { ShownAnswers } from '../../agent-harness/ports/session-forks';
import type { AppConfig } from '../../tokens_manager/config/config';
import { redactConversationFor, viewerOf } from '../utils/viewer-redaction';

/**
 * The answers of a chat its page shows a person, by the page's own decision (`redactConversationFor`), for a copy of it.
 * The rows are read whole, as a fetch of the chat reads them: an answer is judged with its question and by all it was
 * given.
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
    if (found === null) return new Set();
    const { messages } = await redactConversationFor(
      appConfig(),
      viewerOf(actorId, orgId),
      {
        ...found.session,
        _id: sessionId,
        messages: rows.map((row) => row.dto as object),
      },
    );
    return new Set(
      (
        messages as Array<{
          _id?: unknown;
          messageType?: unknown;
          answerHidden?: unknown;
        }>
      )
        .filter(
          (row) =>
            row.messageType === 'bot_response' && row.answerHidden == null,
        )
        .map((row) => String(row._id)),
    );
  };
