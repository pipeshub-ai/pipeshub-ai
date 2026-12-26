import { getConversationRepository } from '../../../libs/repositories/conversation';
import type { CountedAnswers } from '../../agent-harness/ports/collaborator-turns';
import type { ShownAnswers } from '../../agent-harness/ports/session-forks';
import type { AppConfig } from '../../tokens_manager/config/config';
import { runIdOfRow } from '../services/conversation/privacy/label';
import {
  ANSWER_UNCONFIRMED,
  labelMayLack,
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

/** How many runs' answers are read at once. */
const ANSWERS_READ_MAX = 100;

/**
 * The runs whose answer's steps and list allow it to a reader who did not ask (`labelMayLack`). Every asked one after
 * one that is left out is left out too: it was made with that one. A removed answer, or one deleted for its question to
 * be asked again, says nothing of itself any more, and what its run left (the state a coding engine goes on from, its
 * files) is still there for the turns after it, whenever they were asked.
 */
export const countedAnswers: CountedAnswers = async ({
  orgId,
  sessionId,
  runIds,
}) => {
  const out = new Set<string>();
  const inOrder = [...new Set(runIds)].reverse();
  for (let at = 0; at < inOrder.length; at += ANSWERS_READ_MAX) {
    const asked = inOrder.slice(at, at + ANSWERS_READ_MAX);
    const rows = await getConversationRepository().listMessagesOfRuns(
      orgId,
      [sessionId],
      asked,
    );
    for (const id of asked) {
      const answers = rows.filter((row) => runIdOfRow(row) === id);
      if (
        answers.length === 0 ||
        answers.some(
          (row) =>
            row.removedAt != null ||
            // A harness run's label says nothing of an agent's own sign-in.
            labelMayLack(row, { tagset: 0, direct: { agents: [] } }),
        )
      )
        return out;
      out.add(id);
    }
  }
  return out;
};
