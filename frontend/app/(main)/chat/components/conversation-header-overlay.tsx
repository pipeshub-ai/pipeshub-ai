'use client';

import type { ReactNode } from 'react';
import { Flex } from '@radix-ui/themes';
import { useIsMobile } from '@/lib/hooks/use-is-mobile';
import { CHAT_TOP_BAR_HEIGHT, CHAT_TOP_BAR_PHONE_HEIGHT } from './message-area/chat-top-bar';

export interface ConversationHeaderOverlayProps {
  conversationId: string | null;
  /** Share controls; null when the person cannot share. */
  shareGroup: ReactNode;
  /** The chat's Background agents button; null while the chat has no background jobs. */
  backgroundAgents?: ReactNode;
  /** "Permissions in this chat"; null unless the owner's chat holds an "Allow for this chat". */
  grants?: ReactNode;
  /** The Context opener for the column beside the chat, open or shut; drawn last, at the right edge. */
  panelToggle?: ReactNode;
  /** Temporary-chat toggle; only before the first message of a plain chat. */
  temporaryToggle?: ReactNode;
}

/** Top-right items over the conversation, in one row. Editions plug in via config.ts. */
export function ConversationHeaderOverlay({ shareGroup, panelToggle, backgroundAgents = null, grants = null, temporaryToggle }: ConversationHeaderOverlayProps) {
  const isMobile = useIsMobile();
  if (!shareGroup && !panelToggle && !backgroundAgents && !grants && !temporaryToggle) return null;
  return (
    // gap 4 matches ShareHeaderGroup; the ghost Share button's negative margin eats part of it. As tall as the chat's
    // top bar and centred in it, so the row sits level with the chat's title.
    <Flex
      align="center"
      gap="4"
      style={{
        position: 'absolute',
        top: 0,
        // 8px from the right edge, the same as the 24px buttons' 8px from the top of the 40px bar.
        right: 8,
        height: isMobile ? CHAT_TOP_BAR_PHONE_HEIGHT : CHAT_TOP_BAR_HEIGHT,
        zIndex: 'var(--z-float)',
      }}
    >
      {temporaryToggle}
      {grants}
      {backgroundAgents}
      {shareGroup}
      {panelToggle}
    </Flex>
  );
}
