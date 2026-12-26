import { getConversationRepository } from '../../../libs/repositories/conversation';
import type { CountedAnswers } from '../../agent-harness/ports/collaborator-turns';
import type { ShownAnswers } from '../../agent-harness/ports/session-forks';
import type { AppConfig } from '../../tokens_manager/config/config';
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

/**
 * The runs whose answer's steps and list allow it to a reader who did not ask (`labelMayLack`). Every asked answer after
 * one that is left out is left out too: it was made with that one. A removed answer says nothing of itself any more, so
 * it is left out, with every one whose run began before its removal.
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
  const timeOf = (at: unknown): number => new Date(at as string).getTime();
  /** When a run's first row was written. */
  const begun = new Map<string, number>();
  for (const { runId, createdAt } of inOrder)
    if (runId !== undefined && !begun.has(runId))
      begun.set(runId, timeOf(createdAt));
  let removed: number | undefined;
  for (const row of inOrder) {
    if (row.runId === undefined || !asked.has(row.runId)) continue;
    if (row.removedAt != null) {
      removed = Math.max(removed ?? 0, timeOf(row.removedAt));
      continue;
    }
    if (removed !== undefined && !((begun.get(row.runId) ?? 0) > removed))
      break;
    // A harness run's label says nothing of an agent's own sign-in.
    if (labelMayLack(row, { tagset: 0, direct: { agents: [] } })) break;
    out.add(row.runId);
  }
  return out;
};
