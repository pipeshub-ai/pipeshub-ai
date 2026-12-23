import { i18n } from '@/lib/i18n';
import { toast } from '@/lib/store/toast-store';
import { ChatApi } from '../api';
import { useChatStore } from '../store';
import { cancelStreamForSlot } from '../streaming';
import type { ChatSlot } from '../types';
import { clearTemporaryChatPurgePending, clearTemporaryChatSession } from './temporary-chat-session';

/** True once the first question was sent: the server has the chat, or is about to, though its id may still be on the way. */
export const temporaryChatStarted = (slot: ChatSlot): boolean =>
  Boolean(slot.convId || slot.isStreaming || slot.stopping);

function purge(convId: string): void {
  clearTemporaryChatPurgePending(convId);
  void ChatApi.purgeTemporaryConversation(convId).catch(() => undefined);
}

/** Deletes the temporary chat of `slotId`, which the person closed: its answer may still end in this tab, unannounced. */
export function deleteTemporaryChat(slotId: string): void {
  const { slots, updateSlot } = useChatStore.getState();
  const slot = slots[slotId];
  clearTemporaryChatSession();
  if (!slot || !temporaryChatStarted(slot)) return;
  updateSlot(slotId, { temporaryChatDeleted: true });
  // The delete stops the answer to the last question; a regenerate's run is stored nowhere, so only this tab can.
  if (slot.regenerateMessageId) cancelStreamForSlot(slotId);
  if (slot.convId) {
    purge(slot.convId);
  } else {
    // Closed before the server named it: deleted as soon as it does. A question that fails first left no chat behind.
    const stopWaiting = useChatStore.subscribe((state) => {
      const now = state.slots[slotId];
      if (now && !now.convId && temporaryChatStarted(now)) return;
      stopWaiting();
      if (now?.convId) purge(now.convId);
    });
  }
  toast.info(i18n.t('chat.temporaryChatDeleted'));
}
