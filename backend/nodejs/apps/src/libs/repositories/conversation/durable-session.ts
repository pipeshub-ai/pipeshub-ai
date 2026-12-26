import type { DurableSessionScope, HarnessSessionRow } from './types';

/**
 * Whether a durable run of `scope` may write the session `row` (as the MongoDB writer's filter decides it): live,
 * durable, of the run's kind, and its actor's own unless the run is a collaborator's, which writes the session
 * admission bound it to (SS2).
 */
export const durableSessionAdmits = (
  row: HarnessSessionRow,
  scope: DurableSessionScope,
): boolean =>
  row.session.isDeleted !== true &&
  row.harnessVersion === 'durable-v1' &&
  (scope.agentKey !== undefined
    ? row.sessionType === 'agent' && row.session.agentKey === scope.agentKey
    : row.sessionType === 'chat') &&
  (scope.collaborator || row.session.userId === scope.actorId);
