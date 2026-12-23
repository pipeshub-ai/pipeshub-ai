import { getConversationRepository } from '../../../libs/repositories/conversation';
import type { CountedAnswers } from '../../agent-harness/ports/collaborator-turns';
import type { ShownAnswers } from '../../agent-harness/ports/session-forks';
import type { AppConfig } from '../../tokens_manager/config/config';
import {
  labelMayLack,
  redactConversationFor,
  viewerOf,
} from '../utils/viewer-redaction';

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

/**
 * The runs whose answer's steps and list allow it to a reader who did not ask (`labelMayLack`). Every asked answer after
 * one that is left out is left out too: it was made with that one.
 */
export const countedAnswers: CountedAnswers = async ({
  orgId,
  sessionId,
  runIds,
}) => {
  const asked = new Set(runIds);
  const rows = await getConversationRepository().listMessagesOfRuns(
    orgId,
    [sessionId],
    [...asked],
  );
  const out = new Set<string>();
  const inOrder = [...rows].sort((a, b) => (a.seq ?? 0) - (b.seq ?? 0));
  for (const row of inOrder) {
    if (row.runId === undefined || !asked.has(row.runId)) continue;
    // A removed answer keeps no steps to ask.
    if (row.removedAt !== undefined) continue;
    // A harness run's label says nothing of an agent's own sign-in.
    if (labelMayLack(row, { tagset: 0, direct: { agents: [] } })) break;
    out.add(row.runId);
  }
  return out;
};
