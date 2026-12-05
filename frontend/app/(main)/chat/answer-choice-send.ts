'use client';

import { useChatStore } from './store';
import { buildStreamChatRequestForSlot } from './runtime';
import { streamMessageForSlot } from './streaming';
import type { AnswerChoicesBlock } from './answer-choices';

/** Blocks a pick was started from in this page, so a double click sends once (the server also runs a block once). */
const started = new Set<string>();

/**
 * Sends a pick as a normal follow-up carrying `answers: [{ questionUuid: <block id>, optionIds: [<option id>] }]`.
 * The server checks the ids against the block it saved and re-answers the saved question; the text is only what the
 * conversation shows. Returns false when nothing was sent.
 */
export async function chooseAnswerChoice(
  slotId: string,
  block: AnswerChoicesBlock,
  optionId: string,
  message: string,
): Promise<boolean> {
  if (!block.options.some((o) => o.id === optionId) || started.has(block.id)) return false;
  const slot = useChatStore.getState().slots[slotId];
  if (!slot || slot.isStreaming) return false;
  const built = buildStreamChatRequestForSlot(slotId, message);
  if (!built) return false;
  started.add(block.id);
  try {
    await streamMessageForSlot(slotId, message, {
      ...built,
      answers: [{ questionUuid: block.id, optionIds: [optionId] }],
    });
    return true;
  } catch (error) {
    // A refused or failed pick may be tried again.
    started.delete(block.id);
    throw error;
  }
}
