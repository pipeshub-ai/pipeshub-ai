import { getConversationRepository } from '../../../libs/repositories/conversation';
import type { CountedAnswers } from '../../agent-harness/ports/collaborator-turns';
import type { ShownAnswers } from '../../agent-harness/ports/session-forks';
import type { AppConfig } from '../../tokens_manager/config/config';
import { CLOCK_MARGIN_MS } from '../services/conversation/privacy/closure';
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
 * it is left out, with every one whose run was not admitted clearly after its removal (`CLOCK_MARGIN_MS`: the two times
 * are of two clocks, and a removal counts once it is committed): that run may have been given it.
 */
export const countedAnswers: CountedAnswers = async ({
  orgId,
  sessionId,
  runs,
}) => {
  const asked = new Map(runs.map((run) => [run.id, run.admittedAt]));
  const rows = await getConversationRepository().listMessagesOfRuns(
    orgId,
    [sessionId],
    [...asked.keys()],
  );
  const out = new Set<string>();
  const inOrder = [...rows].sort((a, b) => (a.seq ?? 0) - (b.seq ?? 0));
  let removed: number | undefined;
  for (const row of inOrder) {
    if (row.runId === undefined || !asked.has(row.runId)) continue;
    if (row.removedAt != null) {
      removed = Math.max(removed ?? 0, new Date(row.removedAt).getTime());
      continue;
    }
    // Not by the answer's own time: it is written when its run ends.
    if (
      removed !== undefined &&
      !((asked.get(row.runId) ?? 0) > removed + CLOCK_MARGIN_MS)
    )
      break;
    // A harness run's label says nothing of an agent's own sign-in.
    if (labelMayLack(row, { tagset: 0, direct: { agents: [] } })) break;
    out.add(row.runId);
  }
  return out;
};
