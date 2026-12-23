import { i18n } from '@/lib/i18n';
import { toast } from '@/lib/store/toast-store';
import { ChatApi } from '../api';
import { useChatStore } from '../store';
import { cancelStreamForSlot } from '../streaming';
import type { ChatSlot } from '../types';
import { clearTemporaryChatPurgePending, clearTemporaryChatSession } from './temporary-chat-session';

/** True once the first question was sent or is on its way: the server has the chat, or may be about to. */
export const temporaryChatStarted = (slot: ChatSlot): boolean =>
  Boolean(slot.convId || slot.sendPending || slot.isStreaming || slot.stopping || slot.messages.length > 0);

/** Deletes the temporary chat of `slotId`, which the person closed: its answer may still end in this tab, unannounced. */
export function deleteTemporaryChat(slotId: string): void {
  const { slots, updateSlot } = useChatStore.getState();
  const slot = slots[slotId];
  clearTemporaryChatSession();
  if (!slot || !temporaryChatStarted(slot)) return;
  updateSlot(slotId, { temporaryChatDeleted: true });
  // The delete stops the answer to the last question; a regenerate's run is stored nowhere, so only this tab can.
  if (slot.regenerateMessageId) cancelStreamForSlot(slotId);
  // Without an id yet, the stream deletes the chat as soon as the server names it (`deleteIfClosed`).
  if (slot.convId) {
    clearTemporaryChatPurgePending(slot.convId);
    void ChatApi.purgeTemporaryConversation(slot.convId).catch(() => undefined);
  }
  toast.info(i18n.t('chat.temporaryChatDeleted'));
}
