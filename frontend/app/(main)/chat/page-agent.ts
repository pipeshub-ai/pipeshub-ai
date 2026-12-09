'use client';

import { useSearchParams } from 'next/navigation';
import { chatExtension } from '@/config';
import { useChatStore } from './store';

type ChatStoreState = ReturnType<typeof useChatStore.getState>;

/**
 * The agent's chat `conversationId` opens on the main chat page, not on its agent's (`chatExtension.agentChatOnMainPage`),
 * judged from its open slot and its row in any loaded list.
 */
export function agentChatOnMainPage(
  state: Pick<ChatStoreState, 'slots' | 'conversations' | 'sharedConversations' | 'agentConversations' | 'agentSharedConversations'>,
  conversationId: string | null | undefined,
): boolean {
  if (!conversationId) return false;
  const slot = Object.values(state.slots).find((s) => s.convId === conversationId && !s.isTemp);
  const row = [state.sharedConversations, state.conversations, state.agentConversations, state.agentSharedConversations]
    .flat()
    .find((c) => c.id === conversationId);
  if (!slot && !row) return false;
  return chatExtension.agentChatOnMainPage({ slot, row });
}

/**
 * The agent whose page the chat page is: the link's `agentId`, unless the chat the link opens belongs on the main chat
 * page. The rail, the agent's header and New chat follow it; the chat's own routes still take the link's agent.
 */
export function pageAgentOf(
  state: Parameters<typeof agentChatOnMainPage>[0],
  agentId: string | null | undefined,
  conversationId: string | null | undefined,
): string | null {
  const id = agentId?.trim() ? agentId : null;
  return id && agentChatOnMainPage(state, conversationId) ? null : id;
}

/** {@link pageAgentOf} for the current URL. */
export function usePageAgentId(): string | null {
  const params = useSearchParams();
  const raw = params.get('agentId');
  const agentId = raw?.trim() ? raw : null;
  const conversationId = params.get('conversationId');
  const onMainPage = useChatStore((s) => agentId !== null && agentChatOnMainPage(s, conversationId));
  return onMainPage ? null : agentId;
}
