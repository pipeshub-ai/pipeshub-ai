import { i18n } from '@/lib/i18n';
import { useSetupRequiredStore } from '@/lib/store/setup-required-store';
import { toast } from '@/lib/store/toast-store';
import { useChatStore } from '../store';
import { cancelStreamForSlot, deleteOnceNamed } from '../streaming';
import type { ChatSlot } from '../types';
import { purgeJustClosedChat } from './purge-temporary-chat';
import { dropQueuedFor } from './queued-send';
import { clearTemporaryChatSession } from './temporary-chat-session';

/** The setup card holds a refused question of this chat, to be asked again. */
const heldBySetup = (slot: ChatSlot): boolean => {
  const held = useSetupRequiredStore.getState().held;
  return held !== null && useChatStore.getState().slots[held.slotId] === slot;
};

/** True once a question was asked in it: the server has the chat or may be about to, or the question still waits here. */
export const temporaryChatStarted = (slot: ChatSlot): boolean =>
  Boolean(
    slot.convId || slot.sendPending || slot.isStreaming || slot.stopping || slot.messages.length > 0
      || slot.queue?.length || heldBySetup(slot),
  );

/** Deletes the temporary chat of `slotId`, which the person closed: its answer may still end in this tab, unannounced. */
export function deleteTemporaryChat(slotId: string): void {
  const { slots, updateSlot } = useChatStore.getState();
  const slot = slots[slotId];
  clearTemporaryChatSession();
  if (!slot || !temporaryChatStarted(slot)) return;
  if (heldBySetup(slot)) useSetupRequiredStore.getState().dismiss();
  updateSlot(slotId, { temporaryChatDeleted: true, queue: [] });
  // The delete stops the answer to the last question; a regenerate's run is stored nowhere, so only this tab can.
  if (slot.regenerateMessageId) cancelStreamForSlot(slotId);
  const queuedFor = slot.convId ?? slot.durableRun?.sessionId;
  if (queuedFor) dropQueuedFor(queuedFor);
  // Without an id yet, the stream deletes the chat as soon as the server names it (`deleteIfClosed`).
  const sayDeleted = () => toast.info(i18n.t('chat.temporaryChatDeleted'));
  if (!slot.convId) {
    deleteOnceNamed(slotId);
    sayDeleted();
    return;
  }
  void purgeJustClosedChat(slot.convId).then((deleted) => deleted && sayDeleted());
}
