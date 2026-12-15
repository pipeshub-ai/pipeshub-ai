import { harnessHttpCode } from '@/lib/contracts/harness/codes';
import { NOT_APPROVABLE_REASONS, type NotApprovableReason } from '@/lib/contracts/harness/generated/core/enums';
import type { DecisionAuthority, PendingApproval } from './types';

/**
 * 8f: an ask approving can't make run here. In a shared chat whose answer used sources not everyone in it can
 * open, the host's own checks refuse a write however the ask is answered; the worker says so with the ask, the
 * authority read names it, and the card shows Allow disabled with a short reason, keeping Deny. The reason names no
 * source and no person; the decision route refuses an approval of it whatever the card shows.
 */

/** The decision route's refusal of such an approval. */
export const APPROVAL_NOT_POSSIBLE = harnessHttpCode('APPROVAL_NOT_POSSIBLE');

const NOT_APPROVABLE: ReadonlySet<string> = new Set<string>(NOT_APPROVABLE_REASONS);

/** The words for each reason code. */
export const NOT_APPROVABLE_KEYS: Readonly<Record<NotApprovableReason, string>> = {
  shared_sources: 'approvalCard.notApprovable.sharedSources',
  shared_answer: 'approvalCard.notApprovable.sharedAnswer',
  shared_skill: 'approvalCard.notApprovable.sharedSkill',
};

/** A reason code as a response sent it; absent stays absent, and a code this build does not know is the general one. */
export function toNotApprovable(value: unknown): NotApprovableReason | undefined {
  if (value === undefined || value === null) return undefined;
  return typeof value === 'string' && NOT_APPROVABLE.has(value) ? (value as NotApprovableReason) : 'shared_sources';
}

/**
 * The authority read's asks approving can't make run, as far as they are well formed (an id and a code);
 * undefined when it names none. At most 200: a run never holds more open asks.
 */
export function notApprovableAsksOf(value: unknown): Readonly<Record<string, NotApprovableReason>> | undefined {
  if (value === null || typeof value !== 'object' || Array.isArray(value)) return undefined;
  const asks: Record<string, NotApprovableReason> = {};
  let found = 0;
  for (const [id, code] of Object.entries(value as Record<string, unknown>)) {
    const reason = toNotApprovable(code);
    if (id.length === 0 || id === '__proto__' || reason === undefined || found >= 200) continue;
    asks[id] = reason;
    found += 1;
  }
  return found > 0 ? asks : undefined;
}

/**
 * Why approving can't make this call run here, by its reason, the run's authority read, or a refusal of an approval
 * already sent; undefined when it can.
 */
export function notApprovableOf(
  authority: DecisionAuthority | undefined,
  approval: Pick<PendingApproval, 'reason' | 'interactionId'> & { errorCode?: string | null },
): NotApprovableReason | undefined {
  // A live event's reason reaches the card as the server sent it, so its code is read here, not trusted.
  const own = toNotApprovable(approval.reason?.notApprovable);
  if (own !== undefined) return own;
  const named = authority?.notApprovable;
  if (named && Object.prototype.hasOwnProperty.call(named, approval.interactionId)) {
    return toNotApprovable(named[approval.interactionId]);
  }
  return approval.errorCode === APPROVAL_NOT_POSSIBLE ? 'shared_sources' : undefined;
}
