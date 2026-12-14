'use client';

import { useChatStore } from './store';
import { buildStreamChatRequestForSlot } from './runtime';
import { streamMessageForSlot } from './streaming';
import type { AnswerChoicesBlock } from './answer-choices';

/**
 * Blocks a pick was taken from in this page, by conversation and block id, so a double click sends once (the server
 * also runs a block once). Block ids are only unique within a conversation.
 */
const started = new Set<string>();

/**
 * Sends a pick as a normal follow-up carrying `answers: [{ questionUuid: <block id>, optionIds: [<option id>] }]`.
 * The server checks the ids against the block it saved and re-answers the saved question; the text is only what the
 * conversation shows. Returns false when the server did not take the pick (nothing sent, refused or failed): the block
 * can be picked from again.
 */
export async function chooseAnswerChoice(
  slotId: string,
  block: AnswerChoicesBlock,
  optionId: string,
  message: string,
): Promise<boolean> {
  if (!block.options.some((o) => o.id === optionId)) return false;
  const slot = useChatStore.getState().slots[slotId];
  if (!slot || slot.isStreaming) return false;
  const key = JSON.stringify([slot.convId ?? slotId, block.id]);
  if (started.has(key)) return false;
  const built = buildStreamChatRequestForSlot(slotId, message);
  if (!built) return false;
  started.add(key);
  let accepted = false;
  try {
    await streamMessageForSlot(
      slotId,
      message,
      { ...built, answers: [{ questionUuid: block.id, optionIds: [optionId] }] },
      { onSendOutcome: (outcome) => (accepted = 'sent' in outcome) },
    );
  } finally {
    // The stream resolves on a refusal too: only a turn the server took keeps the block picked.
    if (!accepted) started.delete(key);
  }
  return accepted;
}
