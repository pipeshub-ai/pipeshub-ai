import { idOf } from '../../../../modules/enterprise_search/services/conversation/privacy/visibility';
import { attachPopulatedCitations } from '../../../../modules/enterprise_search/utils/utils';

type Row = Record<string, unknown>;

const ANSWER_TYPES = new Set(['bot_response', 'error']);

/**
 * The conversation a durable run's final `RUN_FINISHED` carries: the turn its newest answer ended, as the legacy
 * stream's `frame=turn` sends it. Runs of one session are serialized, so the newest answer is the run's own. Only the
 * turn's rows: the session passed here is the members' view, which no reader check can cut a chat's earlier rows by,
 * and the page merges the frame into the rows it has (NHB-1, NHB-2). `newest`: the chat's latest rows, newest first,
 * as plain rows with their citations populated.
 */
export const finishedTurn = async (
  session: object,
  newest: readonly Row[],
): Promise<Record<string, unknown>> => {
  const at = newest.findIndex((m) =>
    ANSWER_TYPES.has(String(m['messageType'])),
  );
  const answer = newest[at];
  // Its question by id; an answer that names none answers the newest question before it.
  const asked = idOf(answer?.['inReplyTo']);
  const from = newest.findIndex(
    (m, i) =>
      i > at &&
      (asked !== undefined
        ? idOf(m['_id']) === asked
        : m['messageType'] === 'user_query'),
  );
  // Between them, the run's own rows and the cards it stored before its answer; not a note someone sent meanwhile.
  const turn =
    answer === undefined
      ? []
      : newest
          .slice(at, from === -1 ? at + 1 : from + 1)
          .filter(
            (m, i, rows) =>
              i === 0 ||
              i === rows.length - 1 ||
              m['messageType'] === 'tool_call' ||
              (answer['runId'] != null && m['runId'] === answer['runId']),
          )
          .reverse();
  const framed = (await attachPopulatedCitations(
    session,
    turn,
    [],
    null,
    undefined,
    'turn',
  )) as Record<string, unknown>;
  // What the watcher's title is judged by (`displayTitle`), which the member view above drops; the stream's view keeps it for the owner alone.
  const { userId, sharedWith, titleNamed } = session as Record<string, unknown>;
  return { ...framed, userId, sharedWith, titleNamed };
};
