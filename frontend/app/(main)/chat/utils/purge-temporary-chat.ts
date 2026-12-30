import { isProcessedError } from '@/lib/api/api-error';
import { i18n } from '@/lib/i18n';
import { toast } from '@/lib/store/toast-store';
import { ChatApi } from '../api';
import { clearTemporaryChatPurgePending, markTemporaryChatPurgePending } from './temporary-chat-session';

/**
 * Asks the server to delete a closed temporary chat. Its mark stays until the server has done so: after a failure, or a
 * tab closed meanwhile, the next load of the app asks again. Resolves to whether the chat is gone.
 */
export async function purgeTemporaryChat(conversationId: string): Promise<boolean> {
  markTemporaryChatPurgePending(conversationId);
  try {
    await ChatApi.purgeTemporaryConversation(conversationId);
  } catch (error) {
    if (!isProcessedError(error) || error.statusCode !== 404) return false;
  }
  clearTemporaryChatPurgePending(conversationId);
  return true;
}

/** The same for a chat the person just closed, who is told when it failed. */
export async function purgeJustClosedChat(conversationId: string): Promise<boolean> {
  const deleted = await purgeTemporaryChat(conversationId);
  if (!deleted) {
    toast.error(i18n.t('chat.temporaryChatDeleteFailed'), { description: i18n.t('chat.temporaryChatDeleteFailedDescription') });
  }
  return deleted;
}
