import type { ChatSlot, ConversationMessage } from '../types';

const SENT_RUN_KEY_PREFIX = 'pipeshub.chatRun.';

/** Keeps the id of the run this tab started in a chat, so Stop can still name it after a reload of the tab. */
export function rememberSentRun(convId: string, runId: string): void {
  try {
    sessionStorage.setItem(SENT_RUN_KEY_PREFIX + convId, runId);
  } catch {
    // No storage: after a reload the run cannot be stopped, but its answer still arrives.
  }
}

function sentRunOf(convId: string): string | null {
  try {
    return sessionStorage.getItem(SENT_RUN_KEY_PREFIX + convId);
  } catch {
    return null;
  }
}

/**
 * The id a cancel must name for a run that kept going after this tab's connection dropped. While a
 * question has no answer yet, its row is the last one and carries the run's id, if the server names its
 * runs; otherwise the id is the one this tab sent. Once an answer exists the run is over (or is a
 * regenerate, whose id is on no row yet), so there is nothing to name.
 */
export function remoteRunIdOf(
  messages: readonly ConversationMessage[] | null | undefined,
  convId: string,
): string | null {
  const last = messages?.[messages.length - 1];
  if (last?.messageType !== 'user_query') return null;
  return typeof last.runId === 'string' && last.runId.length > 0 ? last.runId : sentRunOf(convId);
}

/** A run that outlived a reload and this person may stop: the composer then shows Stop in place of Send. */
export function isRemoteRunStoppable(
  slot: Pick<ChatSlot, 'isStreaming' | 'remoteRunInProgress' | 'remoteRunId'> | null | undefined,
): boolean {
  return Boolean(slot && !slot.isStreaming && slot.remoteRunInProgress && slot.remoteRunId);
}
