import { eq } from '../../id-filter-guard/mongo';
import { asMongoSession } from '../durable-transaction/mongo';
import type { Tx } from '../../uow';
import { ClientSession } from 'mongoose';
import { AgentWorkspaceHeadModel } from '../execution/schema/execution.schema';
import { checkedWorkspaceHeadMove, type WorkspaceHeadMove } from './move';

export type { WorkspaceHeadMove };

/**
 * The one CAS on `agentWorkspaceHeads`, shared by the journal commit's
 * `workspaceHeadCAS` and the workspace store: from 0 it inserts (the unique
 * (orgId, workspaceId) index makes a concurrent creator lose) or takes a head
 * kept at 0 that is not retired; otherwise it moves only from
 * `expectedRevision`. A retired head moves only by a move that reopens it.
 * false when the head was elsewhere.
 */
export async function moveWorkspaceHead(
  given: WorkspaceHeadMove,
  now: number,
  sessionHandle: Tx | ClientSession,
): Promise<boolean> {
  const move = checkedWorkspaceHeadMove(given);
  const updatedAt = now;
  const session = asMongoSession(sessionHandle);
  if (move.reopen === true) {
    const reopened = await AgentWorkspaceHeadModel.updateOne(
      {
        orgId: eq(move.orgId),
        workspaceId: eq(move.workspaceId),
        revision: eq(move.expectedRevision),
        retired: true,
      },
      {
        $set: { revision: move.revision, runId: move.runId, updatedAt },
        $unset: { retired: 1 },
      },
      { session },
    );
    return reopened.modifiedCount === 1;
  }
  if (move.expectedRevision === 0) {
    const created = move.onCreate
      ? {
          revision: move.revision,
          runId: move.runId,
          updatedAt,
          forkOf: {
            workspaceId: move.onCreate.forkOf.workspaceId,
            revision: move.onCreate.forkOf.revision,
          },
          mergeBase: move.onCreate.mergeBase,
        }
      : { revision: move.revision, runId: move.runId, updatedAt };
    const prior = await AgentWorkspaceHeadModel.findOneAndUpdate(
      { orgId: eq(move.orgId), workspaceId: eq(move.workspaceId) },
      { $setOnInsert: created },
      { upsert: true, returnDocument: 'before', session },
    ).lean();
    if (prior === null) return true;
    if (prior.revision !== 0) return false;
    // A head kept at 0 (a reopened root that was never written) is created over, from 0 only.
    const result = await AgentWorkspaceHeadModel.updateOne(
      {
        orgId: eq(move.orgId),
        workspaceId: eq(move.workspaceId),
        revision: 0,
        retired: { $ne: true },
      },
      { $set: created },
      { session },
    );
    return result.modifiedCount === 1;
  }
  const result = await AgentWorkspaceHeadModel.updateOne(
    {
      orgId: eq(move.orgId),
      workspaceId: eq(move.workspaceId),
      revision: eq(move.expectedRevision),
      retired: { $ne: true },
    },
    { $set: { revision: move.revision, runId: move.runId, updatedAt } },
    { session },
  );
  return result.modifiedCount === 1;
}
