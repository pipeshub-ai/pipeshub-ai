import { approvalAskRules } from '@/config';
import { APPROVAL_NOT_POSSIBLE, notApprovableOf } from './not-approvable';
import type { ApprovalReason, DecisionAuthority, PendingApproval } from './types';

/**
 * Whether the viewer may approve this call. An ask a rule decides goes by that rule, and Approve stays hidden until
 * the authority is known: the person who asked must never be offered it. `perCall`: the authority is this call's own
 * (the approvals queue), not the run's. 8f: an ask approving can't make run is nobody's to approve.
 */
export function mayApprove(
  authority: DecisionAuthority | undefined,
  reason: ApprovalReason | undefined,
  perCall = false,
  interactionId?: string,
): boolean {
  if (reason?.notApprovable !== undefined) return false;
  if (interactionId !== undefined && notApprovableOf(authority, { reason, interactionId }) !== undefined) return false;
  if (!approvalAskRules.holds(reason)) return authority ? authority.approve : true;
  if (!authority) return false;
  if (perCall) return authority.approve;
  return (
    approvalAskRules.mayApprove(authority, { reason, ...(interactionId !== undefined ? { interactionId } : {}) }) ??
    authority.approve
  );
}

/** The viewer may approve this card: by `mayApprove`, and not once their own approval of it is counted or refused as one that can't run. */
export function mayApproveCard(
  authority: DecisionAuthority | undefined,
  approval: Pick<PendingApproval, 'reason' | 'approvedByYou' | 'interactionId'> & { errorCode?: string | null },
  perCall = false,
): boolean {
  if (approval.approvedByYou === true) return false;
  if (approval.errorCode === APPROVAL_NOT_POSSIBLE) return false;
  return mayApprove(authority, approval.reason, perCall, approval.interactionId);
}

