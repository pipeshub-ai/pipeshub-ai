import { getConversationRepository } from '../../../../../libs/repositories/conversation';
import type {
  SessionActor,
  SessionScope,
} from '../../../../../libs/repositories/conversation';
import { isLockTimeout } from '../../../../../libs/repositories/errors';
import type { Tx } from '../../../../../libs/repositories/uow';
import {
  ConflictError,
  NotFoundError,
} from '../../../../../libs/errors/http.errors';
import { AuthenticatedUserRequest } from '../../../../../libs/middlewares/types';
import { DuplicateMessageError, RunLostError } from '../domain/errors';
import {
  claimLease,
  conversationContextOf,
} from '../http/conversation-context';
import { LeaseHandle, LeaseLostError, RunHold } from './run-lease';
import { releaseRun, reserveRun, RunReservation } from '../../../utils/utils';
import { TurnLifecycle, TurnOutcome } from './turn-lifecycle';

/**
 * A handler's hold on its turn. Without a lease `settle` does nothing and the same exit paths run
 * unchanged.
 */
export interface TurnGate {
  readonly lease?: LeaseHandle;
  /** Without a lease: what the turn's writes are fenced on. */
  readonly hold?: RunHold;
  /** Neither: another run has the chat (`TurnRun.beside`). */
  readonly beside?: true;
  /** Stops the heartbeat and releases the lease; only the first call acts. */
  settle(outcome: TurnOutcome): Promise<void>;
}

/**
 * Takes the lease `runLease()` acquired and starts its heartbeat; `onLost` runs once when a renew
 * fails. Throws `LeaseLostError` when the response closed before the handler started.
 */
export function openTurnGate(
  req: AuthenticatedUserRequest,
  onLost: () => void,
): TurnGate {
  if (conversationContextOf(req).extended !== true) {
    return unleasedGate();
  }
  return holdLease(claimLease(req), onLost);
}

/** The gate for a first send, whose lease was created with the session and so never went through `runLease()`. */
export const holdLease = (lease: LeaseHandle, onLost: () => void): TurnGate => {
  const lifecycle = new TurnLifecycle(lease);
  lease.startHeartbeat(onLost);
  return { lease, settle: (outcome) => lifecycle.settle(outcome) };
};

/** The gate of a turn without a lease: nothing is held, so `settle` does nothing. */
export const unleasedGate = (): TurnGate => ({
  settle: () => Promise.resolve(),
});

/** The gate of a turn without a lease that reserved its thread with `reserveRun`: settling gives the thread back if the run left it in progress. */
export const reservedGate = (reservation: RunReservation | null): TurnGate => ({
  ...(reservation && {
    hold: {
      runId: reservation.runId,
      renew: (tx?: Tx | null) =>
        getConversationRepository().holdRun(reservation, tx ?? undefined),
    },
  }),
  settle: () => releaseRun(reservation),
});

/**
 * The gate of a turn that is answered whether or not the chat is free (the non-streaming routes): it reserves a free
 * chat as a streamed turn does, and is answered beside a run that has it. Throws when the chat was deleted or got
 * another owner since the request was let in.
 */
export const reservedOrBesideGate = async (
  scope: SessionScope,
  id: string,
  actor: SessionActor,
): Promise<TurnGate> => {
  const reserve = (): Promise<RunReservation | null> =>
    reserveRun(scope, id, actor, 0);
  let reservation: RunReservation | null;
  try {
    // A row held too long says nothing of a run: asked once more, and refused when it is still held.
    reservation = await reserve().catch((error: unknown) => {
      if (isLockTimeout(error)) return reserve();
      throw error;
    });
  } catch (error: unknown) {
    if (!(error instanceof ConflictError) || isLockTimeout(error)) throw error;
    return { ...unleasedGate(), beside: true };
  }
  if (!reservation) throw new NotFoundError('Conversation not found');
  return reservedGate(reservation);
};

/** How a turn that threw ends: a rejected duplicate returns the session to idle, a lost lease is a stop. */
export const outcomeForError = (error: unknown): TurnOutcome =>
  error instanceof DuplicateMessageError
    ? 'duplicate'
    : error instanceof LeaseLostError || error instanceof RunLostError
      ? 'stopped'
      : 'failed';
