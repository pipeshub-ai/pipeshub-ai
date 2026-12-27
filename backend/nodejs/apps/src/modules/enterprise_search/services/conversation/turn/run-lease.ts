import type { Tx } from '../../../../../libs/repositories/uow';
import { ConversationStatus } from '../../../constants/constants';

/** A turn's exclusive hold on its conversation, for policies that serialize turns. */
export interface LeaseHandle {
  readonly runId: string;
  readonly sessionId: string;
  readonly orgId: string;
  /** The user whose turn holds the lease. */
  readonly userId: string;
  /** Extends the lease; false when this run no longer holds it. */
  renew(tx?: Tx | null): Promise<boolean>;
  /** Idempotent; clears only its own lease (conditional on `activeRun.runId`). */
  release(status: ConversationStatus, options?: ReleaseOptions): Promise<void>;
  /** Renews every 15 s; stops and calls `onLost` once when a renew finds the lease gone or none has worked for 35 s. */
  startHeartbeat(onLost: () => void): void;
  stopHeartbeat(): void;
}

/** What a turn's writes are fenced on: its lease or, without one, its reservation of the chat. */
export type RunHold = Pick<LeaseHandle, 'runId' | 'renew'>;

export interface ReleaseOptions {
  /** No turn ran: put back the status and `failReason` the session had before `acquire`, when it had one. */
  restorePrevious?: boolean;
}

/** The run lost its lease (takeover or expiry) before a terminal write; the caller drops the write. */
export class LeaseLostError extends Error {
  constructor(readonly runId: string) {
    super(`Run ${runId} no longer holds the conversation lease`);
    this.name = 'LeaseLostError';
  }
}
