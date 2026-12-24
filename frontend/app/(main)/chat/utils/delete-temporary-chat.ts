import { i18n } from '@/lib/i18n';
import { toast } from '@/lib/store/toast-store';
import { ChatApi } from '../api';
import { useChatStore } from '../store';
import { cancelStreamForSlot } from '../streaming';
import { clearTemporaryChatPurgePending, clearTemporaryChatSession } from './temporary-chat-session';

/** Deletes the temporary chat of `slotId`, which the person closed: its answer may still end in this tab, unannounced. */
export function deleteTemporaryChat(slotId: string, convId: string): void {
  const { slots, updateSlot } = useChatStore.getState();
  clearTemporaryChatSession();
  clearTemporaryChatPurgePending(convId);
  updateSlot(slotId, { temporaryChatDeleted: true });
  // The delete stops the answer to the last question; a regenerate's run is stored nowhere, so only this tab can.
  if (slots[slotId]?.regenerateMessageId) cancelStreamForSlot(slotId);
  void ChatApi.purgeTemporaryConversation(convId).catch(() => undefined);
  toast.info(i18n.t('chat.temporaryChatDeleted'));
}
