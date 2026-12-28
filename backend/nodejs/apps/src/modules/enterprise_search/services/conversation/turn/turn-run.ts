import { createUnitOfWork } from '../../../../../libs/repositories/doc-store';
import type { Tx } from '../../../../../libs/repositories/uow';
import { isReplicaSet } from '../../../../../libs/utils/replica-set';
import { IMessage, StoredId } from '../../../types/conversation.interfaces';
import type { SourcesGiven } from '../../../../agent-harness/domain/sources-given';
import {
  joinLabels,
  type TurnLabel,
} from '../../../../agent-harness/domain/turn-labels';
import { runIdOfRow } from '../privacy/label';
import { fencedWrite } from './fenced-write';
import { LeaseHandle, RunHold } from './run-lease';

/**
 * What a turn's terminal writes need to know. `lease` is absent when nothing is
 * fenced; the authorship fields are written either way.
 */
export interface TurnRun {
  readonly lease?: LeaseHandle;
  /** Without a lease: the turn's reservation of its chat, which ends when another run takes it (`reservedGate`). */
  readonly hold?: RunHold;
  /**
   * Answered while another run has the chat: the turn stores its rows and leaves the chat's status, failure and activity
   * to that run (`patchTurnSession`).
   */
  readonly beside?: true;
  /** The run id the client sent (`sentRunId`): without a lease the request passes it on, so the AI backend runs under it. */
  readonly runId?: string;
  readonly requestedBy?: StoredId;
  /** The `user_query` row this turn answers. */
  readonly inReplyTo?: StoredId;
  /** Set when an agent other than the conversation's own answers this turn; stamped on every row the turn writes. */
  readonly respondingAgentKey?: string;
  /** A regeneration: the id of the answer row this turn writes its new answer over (same `_id`), for those who watch it. */
  readonly replaces?: string;
  /** A regeneration: whether it carried out an action so far, which a failure that leaves the old answer must tell of. */
  readonly ranAction?: () => boolean;
  /** A regeneration that edits its question: the new question, saved with the new answer and shown with it meanwhile. */
  readonly editedQuestion?: string;
  /** The turn's model was given what earlier turns' tools returned (`givesEarlierResults`): every row it writes says so. */
  readonly earlierResults?: true;
  /** What the earlier answers the turn's model was given used (`sourcesGivenBy`); the answer it writes keeps it. */
  readonly sourcesGiven?: SourcesGiven;
  /** The turn's question repeats words whose sources nobody names (`withUnnamedWords`): its answer's label is unknown. */
  readonly unnamedWords?: true;
  /** The agents the turn's rows are kept to the users of (`IMessage.agentUsersOnly`); stamped on every row it writes. */
  readonly agentUsersOnly?: readonly string[];
}

/**
 * Stamps a row a turn produces (`bot_response`, `error`, `tool_call`) with who asked, what it answers, which run wrote it
 * and the agents its turn is kept to the users of.
 */
export const stampTurnRow = (message: IMessage, run?: TurnRun): IMessage => {
  if (run === undefined) return message;
  // Without a lease (the flag off) the AI backend's own run, which the files the run writes name too: the id the client
  // sent, else the one the answer's steps name. A row that names no run cannot be found as the writer of its files.
  const runId = run.lease?.runId ?? run.runId ?? runIdOfRow(message);
  return {
    ...message,
    // Only a harness run is given a memory. What an earlier answer took from one counts by `sourcesGiven`.
    ...(message.sourcesRead && {
      sourcesRead: { ...message.sourcesRead, memories: false },
    }),
    ...(run.requestedBy && { requestedBy: String(run.requestedBy) }),
    ...(run.inReplyTo && { inReplyTo: String(run.inReplyTo) }),
    ...(runId !== undefined && { runId }),
    ...(run.respondingAgentKey && {
      respondingAgentKey: run.respondingAgentKey,
    }),
    ...(run.earlierResults === true && { earlierResults: true }),
    ...(run.sourcesGiven !== undefined &&
      message.messageType !== 'tool_call' && {
        sourcesGiven: run.sourcesGiven,
      }),
    ...(run.unnamedWords === true &&
      message.messageType !== 'tool_call' && {
        label: joinLabels([message.label ?? null, null]),
      }),
    ...(run.agentUsersOnly !== undefined &&
      run.agentUsersOnly.length > 0 && {
        agentUsersOnly: [...run.agentUsersOnly],
      }),
  };
};

/** What the AI backend is told of a first turn whose question repeats words nobody names, with no history beside it. */
export const unnamedWordsGiven = (
  run: Pick<TurnRun, 'unnamedWords' | 'sourcesGiven'>,
): { historyLabel?: TurnLabel; sourcesGiven?: SourcesGiven } =>
  run.unnamedWords === true
    ? { historyLabel: joinLabels([null]), sourcesGiven: run.sourcesGiven }
    : {};

/** The run id a send names (`body.runId`), which the request passes on to the AI backend when it holds no lease. */
export const sentRunId = (body: unknown): { runId?: string } => {
  const runId = (body as { runId?: unknown } | null | undefined)?.runId;
  return typeof runId === 'string' && runId !== '' ? { runId } : {};
};

/** What a turn asked again changes beside its answer, in the unit that writes it: both or neither. */
export interface TurnRewrite {
  before(tx: Tx | null): Promise<void>;
  after(tx: Tx | null): Promise<void>;
}

/** Runs a turn write fenced on the turn's hold on its chat, or plainly in `tx` when it has none. */
export const turnWrite = <T>(
  run: TurnRun | undefined,
  tx: Tx | null | undefined,
  fn: (tx: Tx | null) => Promise<T>,
): Promise<T> => {
  const hold = run?.lease ?? run?.hold;
  return hold ? fencedWrite(hold, fn, tx) : fn(tx ?? null);
};

/** One short unit of work: a transaction on PostgreSQL and on a Mongo replica set, plain writes on a standalone server. */
export const inShortTransaction = <T>(
  work: (tx: Tx) => Promise<T>,
): Promise<T> => createUnitOfWork(isReplicaSet()).run(work);
