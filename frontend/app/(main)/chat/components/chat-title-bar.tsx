'use client';

import { Flex, Text } from '@radix-ui/themes';
import { MaterialIcon } from '@/app/components/ui/MaterialIcon';
import { useNavHidden } from '@/app/components/sidebar/use-nav-hidden';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { useChatStore } from '../store';
import { ChatTopBar } from './message-area/chat-top-bar';

/**
 * The open chat's top bar: its title on the left, clear of the sidebar's reopen button, over the
 * fade the transcript dissolves into. A chat with no title yet keeps the fade alone.
 */
export function ChatTitleBar() {
  const navHidden = useNavHidden();
  const isMobile = useIsMobile();
  const title = useChatStore((s) => {
    const slotId = s.activeSlotId;
    const slot = slotId ? s.slots[slotId] : undefined;
    if (!slotId || !slot) return null;
    const id = slot.convId;
    // The sidebar rows follow renames; the loaded conversation covers chats beyond the loaded page.
    const listed = id
      ? (s.conversations.find((c) => c.id === id) ??
        s.sharedConversations.find((c) => c.id === id) ??
        s.agentConversations.find((c) => c.id === id))
      : undefined;
    return listed?.title || slot.conversationTitle || s.pendingConversations[slotId]?.title || null;
  });

  return (
    <ChatTopBar
      testId="chat-title-bar"
      phone={isMobile}
      clearNavButton={navHidden}
      leading={
        title ? (
          // Leaves the share group, drawn over the bar's right side, its room.
          <Flex align="center" gap="2" style={{ minWidth: 0, maxWidth: 'calc(100% - 160px)' }}>
            <MaterialIcon name="assistant" size={16} color="var(--text-secondary)" />
            <Text size="2" weight="medium" truncate style={{ color: 'var(--text-primary)', minWidth: 0 }}>
              {title}
            </Text>
          </Flex>
        ) : null
      }
    />
  );
}
