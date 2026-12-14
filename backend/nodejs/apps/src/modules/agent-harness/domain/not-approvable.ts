import {
  NOT_APPROVABLE_REASONS,
  type NotApprovableReason,
} from '../contracts/generated/core/enums';
import type { JournalEvent } from './journal';

/**
 * 8f: an ask approving can't make run here. The worker reads the host's own checks before it asks, and names why
 * they would refuse the call however it is answered (`interaction.explained` `notApprovable`): in a shared chat,
 * nothing a run read that not everyone can open may leave from here. The card offers no Allow, the decision route
 * refuses an approval of it from the journal at decision time, and the checks still judge the call when it runs.
 * The reason never names a source or a person.
 */
export const NOT_APPROVABLE_FIELD = 'notApprovable';

const REASONS: ReadonlySet<string> = new Set(NOT_APPROVABLE_REASONS);

/** What the person reads when an approval of such an ask is refused. */
export const APPROVAL_NOT_POSSIBLE_MESSAGE =
  "This chat is shared, and this answer used sources not everyone here can open, so the action can't run here";

/**
 * Why approving can't make the ask run, from the worker's reason; null when it can. A value this build does not know
 * is still a refusal (the most general one): the worker said approving can't help.
 */
export function notApprovableOf(
  data: Readonly<Record<string, unknown>>,
): NotApprovableReason | null {
  const value = data[NOT_APPROVABLE_FIELD];
  if (value === undefined || value === null) return null;
  return typeof value === 'string' && REASONS.has(value)
    ? (value as NotApprovableReason)
    : 'shared_sources';
}

/** The run's asks approving can't make run, by interaction id, as the worker explained them. */
export function notApprovableAsks(
  events: readonly JournalEvent[],
): Map<string, NotApprovableReason> {
  const found = new Map<string, NotApprovableReason>();
  for (const event of events) {
    if (event.type !== 'interaction.explained' || event.writer !== 'worker') {
      continue;
    }
    const data = event.data ?? {};
    const id = data['interactionId'];
    const reason = notApprovableOf(data);
    if (typeof id === 'string' && reason !== null) found.set(id, reason);
  }
  return found;
}

/** The run's open asks approving can't make run, by interaction id: those requested and not yet resolved. */
export function openNotApprovableAsks(
  events: readonly JournalEvent[],
): Map<string, NotApprovableReason> {
  const open = new Set<string>();
  for (const event of events) {
    const id = event.data?.['interactionId'];
    if (typeof id !== 'string') continue;
    if (event.type === 'interaction.requested') open.add(id);
    if (event.type === 'interaction.resolved') open.delete(id);
  }
  const found = notApprovableAsks(events);
  for (const id of [...found.keys()]) {
    if (!open.has(id)) found.delete(id);
  }
  return found;
}
