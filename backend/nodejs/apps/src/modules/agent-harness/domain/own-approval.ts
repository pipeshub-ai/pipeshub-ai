import { canonicalDigest } from '../contracts/canonical-json';
import { approvalBindingDigests } from './interactions';
import type { JournalEvent } from './journal';
import { principalRefFor } from './run-spec';

/** A write the worker asks Node to make for a call a person approved (ADR-SCH-01 D3, ADR-MEM-04 D3). */
export interface ApprovedCallRequest {
  interactionId: string;
  toolId: string;
  /** The arguments the write is made with: the call's, or the person's edit of them (AP-06). */
  arguments: unknown;
  /** The digest of the arguments the model called with, which the interaction is keyed on. */
  callArgsDigest?: string;
  /** The name a `call_tool` wrapper named, when the model called through it. */
  calledAs?: string;
}

interface Approval {
  /** The request's `bindingDigest`: what the person was asked about. */
  binding: unknown;
  decision: unknown;
  by: unknown;
  channel: unknown;
  editedDigest: string | undefined;
}

function approvalOf(
  events: readonly JournalEvent[],
  runId: string,
  interactionId: string,
): Approval | null {
  const resolved = events.find(
    (event) =>
      event.type === 'interaction.resolved' &&
      (event.runId === undefined || event.runId === runId) &&
      event.data?.['interactionId'] === interactionId,
  );
  if (resolved === undefined) return null;
  const requested = events.find(
    (event) =>
      event.type === 'interaction.requested' &&
      (event.runId === undefined || event.runId === runId) &&
      event.data?.['interactionId'] === interactionId,
  );
  const data = resolved.data ?? {};
  // AP-06: the edit is journaled inline as `answerRef`, its hash the edit's digest; the audit chain's
  // `editedArgsDigest` is that hash, but audit fields are never stored in the journal.
  const ref = data['answerRef'] as { hash?: unknown } | undefined;
  return {
    binding: requested?.data?.['bindingDigest'],
    decision: data['decision'],
    by: data['by'],
    channel: data['channel'],
    editedDigest:
      data['decision'] === 'approved' && typeof ref?.hash === 'string'
        ? ref.hash
        : undefined,
  };
}

/** The meta-tool a lazily found tool is called through (`harness_core.tools.call_tool.CALL_TOOL`). */
const CALL_TOOL_NAME = 'call_tool';
/**
 * Why the run's journal does not hold its person's own approval of exactly this call, or null when it does. The
 * worker holds no credential of the person, so a write made for them stands only on their `approved` decision,
 * made now: never an approver deciding for them, a held grant Node applied (`system`), or an org rule. The
 * arguments must be the ones approved (the edited ones, when the person edited the call), and the request the
 * decision answered must be about this tool with these arguments.
 */
export function ownApprovalProblem(
  events: readonly JournalEvent[],
  run: { runId: string; actorId: string },
  request: ApprovedCallRequest,
  expectedToolId: string,
): string | null {
  if (request.toolId !== expectedToolId) return 'not this tool';
  const approval = approvalOf(events, run.runId, request.interactionId);
  if (approval === null) return 'no decision';
  if (approval.decision !== 'approved') return 'not approved';
  if (
    approval.by !== principalRefFor(run.actorId) ||
    approval.channel === 'system'
  ) {
    return 'not the person’s own decision';
  }
  const digest = canonicalDigest(request.arguments);
  const callDigest = request.callArgsDigest ?? digest;
  // Reached through `call_tool`, the call the person approved was the wrapper over these same arguments: its
  // digest is recomputed here from the arguments sent, never taken on trust. A model sometimes wraps it twice
  // (`call_tool` naming `call_tool`); the kernel runs the inner call, so that shape is recomputed too.
  const wrapped: string[] =
    request.calledAs !== undefined
      ? [
          canonicalDigest({
            name: request.calledAs,
            arguments: request.arguments,
          }),
          canonicalDigest({
            name: CALL_TOOL_NAME,
            arguments: { name: request.calledAs, arguments: request.arguments },
          }),
        ]
      : [];
  if (approval.editedDigest !== undefined) {
    if (digest !== approval.editedDigest) return 'not the arguments as edited';
  } else if (callDigest !== digest && !wrapped.includes(callDigest)) {
    return 'other arguments';
  }
  if (
    typeof approval.binding !== 'string' ||
    !approvalBindingDigests(
      request.interactionId,
      request.toolId,
      callDigest,
    ).includes(approval.binding)
  ) {
    return 'another call';
  }
  return null;
}
