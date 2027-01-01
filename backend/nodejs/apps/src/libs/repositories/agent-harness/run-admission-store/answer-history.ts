import { envFlag } from '../../../utils/env-flags';
import {
  getConversationRepository,
  type HistoryRevisions,
} from '../../conversation';
import type { Tx } from '../../uow';

/**
 * Memory v2, answer marks: the rows ahead of the question this admission just stored, read in its unit, so the run
 * can be claimed only with it. The run's end marks its answer only while the question's rows ahead still read the
 * same: a row retired or rewritten while the run worked leaves the answer unmarked. Undefined while answers are not
 * served, or when the question has no `seq` (left unmarked).
 */
export async function admittedHistory(
  orgId: string,
  userMessageKey: string,
  tx: Tx,
): Promise<HistoryRevisions | undefined> {
  if (!envFlag('HARNESS_MEMORY_PACKET_ANSWERS')) return undefined;
  const [read] = await getConversationRepository().historyRevisions(
    orgId,
    [userMessageKey],
    tx,
  );
  return read === undefined
    ? undefined
    : { rows: read.rows, live: read.live, revs: read.revs };
}
