import mongoose, { ClientSession, Types } from 'mongoose';
import { isReplicaSet } from '../../../../../libs/utils/replica-set';
import { IMessage } from '../../../types/conversation.interfaces';
import { fencedWrite } from './fenced-write';
import { LeaseHandle } from './run-lease';

/**
 * What a turn's terminal writes need to know. `lease` is absent when nothing is
 * fenced; the authorship fields are written either way.
 */
export interface TurnRun {
  readonly lease?: LeaseHandle;
  readonly requestedBy?: Types.ObjectId;
  /** The `user_query` row this turn answers. */
  readonly inReplyTo?: Types.ObjectId;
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
        ...(run.requestedBy && { requestedBy: run.requestedBy }),
        ...(run.inReplyTo && { inReplyTo: run.inReplyTo }),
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

/** Runs a turn write fenced on the lease, or plainly on `dbSession` when the turn holds none. */
export const turnWrite = <T>(
  run: TurnRun | undefined,
  dbSession: ClientSession | null | undefined,
  fn: (dbSession: ClientSession | null) => Promise<T>,
): Promise<T> =>
  run?.lease ? fencedWrite(run.lease, fn) : fn(dbSession ?? null);

/** One short transaction on a replica set, a plain call on a standalone server. */
export const inShortTransaction = async <T>(
  work: (session: ClientSession | null) => Promise<T>,
): Promise<T> => {
  if (!isReplicaSet()) return work(null);
  const session = await mongoose.startSession();
  try {
    let result: T | undefined;
    await session.withTransaction(async () => {
      result = await work(session);
    });
    return result as T;
  } finally {
    await session.endSession();
  }
};
