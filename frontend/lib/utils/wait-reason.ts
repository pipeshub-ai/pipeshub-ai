// Written by the backend (WAITING_FOR_PARSING_CAPACITY in backend/python/app/utils/user_errors.py).
const WAIT_REASON_PREFIX = 'Waiting for parsing capacity';

/** Whether a reason is the one a record waiting for a parsing slot carries, whatever status it shows now. */
export function isWaitReasonText(reason: string | null | undefined): boolean {
  return !!reason?.trim().startsWith(WAIT_REASON_PREFIX);
}

/**
 * Whether a record's `reason` should be shown while the record is QUEUED or IN_PROGRESS: it is waiting
 * for a parsing slot, and the reason says so. Every other reason on those statuses stays hidden, such as
 * the generic "will retry" of a transient requeue. The wording is the signal, since the Knowledge Hub
 * list carries no other marker.
 */
export function isWaitReasonShown(
  status: string | null | undefined,
  reason: string | null | undefined,
): boolean {
  if (status !== 'QUEUED' && status !== 'IN_PROGRESS') return false;
  return isWaitReasonText(reason);
}
