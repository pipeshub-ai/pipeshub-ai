import { createUnitOfWork } from '../../../../../libs/repositories/doc-store';
import type { Tx } from '../../../../../libs/repositories/uow';
import { isReplicaSet } from '../../../../../libs/utils/replica-set';
import { IMessage, StoredId } from '../../../types/conversation.interfaces';
import { fencedWrite } from './fenced-write';
import { LeaseHandle } from './run-lease';

/**
 * What a turn's terminal writes need to know. `lease` is absent when nothing is
 * fenced; the authorship fields are written either way.
 */
export interface TurnRun {
  readonly lease?: LeaseHandle;
  readonly requestedBy?: StoredId;
  /** The `user_query` row this turn answers. */
  readonly inReplyTo?: StoredId;
  /** Set when an agent other than the conversation's own answers this turn; stamped on every row the turn writes. */
  readonly respondingAgentKey?: string;
  /** A regeneration: the id of the answer row this turn writes its new answer over (same `_id`), for those who watch it. */
  readonly replaces?: string;
  /** A regeneration that edits its question: the new question, saved with the new answer and shown with it meanwhile. */
  readonly editedQuestion?: string;
  /** The turn's model was given what earlier turns' tools returned (`givesEarlierResults`): every row it writes says so. */
  readonly earlierResults?: true;
  /** The agents the turn's rows are kept to the users of (`IMessage.agentUsersOnly`); stamped on every row it writes. */
  readonly agentUsersOnly?: readonly string[];
}

/**
 * Stamps a row a turn produces (`bot_response`, `error`, `tool_call`) with who asked, what it answers, which run wrote it
 * and the agents its turn is kept to the users of.
 */
export const stampTurnRow = (message: IMessage, run?: TurnRun): IMessage =>
  run === undefined
    ? message
    : {
        ...message,
        ...(run.requestedBy && { requestedBy: String(run.requestedBy) }),
        ...(run.inReplyTo && { inReplyTo: String(run.inReplyTo) }),
        ...(run.lease && { runId: run.lease.runId }),
        ...(run.respondingAgentKey && {
          respondingAgentKey: run.respondingAgentKey,
        }),
        ...(run.earlierResults === true && { earlierResults: true }),
        ...(run.agentUsersOnly !== undefined &&
          run.agentUsersOnly.length > 0 && {
            agentUsersOnly: [...run.agentUsersOnly],
          }),
      };

/** Runs a turn write fenced on the lease, or plainly in `tx` when the turn holds none. */
export const turnWrite = <T>(
  run: TurnRun | undefined,
  tx: Tx | null | undefined,
  fn: (tx: Tx | null) => Promise<T>,
): Promise<T> => (run?.lease ? fencedWrite(run.lease, fn, tx) : fn(tx ?? null));

/** One short unit of work: a transaction on PostgreSQL and on a Mongo replica set, plain writes on a standalone server. */
export const inShortTransaction = <T>(
  work: (tx: Tx) => Promise<T>,
): Promise<T> => createUnitOfWork(isReplicaSet()).run(work);
