'use client';

import { useEffect, useState } from 'react';
import { ChatApi } from '@/chat/api';
import type { ProjectChatVisibility } from '@/chat/project-types';

export interface ChatProjectAccess {
  /** `project`: everyone who can open the chat's project can read it. `unknown`: the read failed. */
  access: ProjectChatVisibility | 'loading' | 'unknown';
  /** The project the chat is in, or null. */
  projectId: string | null;
}

const LOADING: ChatProjectAccess = { access: 'loading', projectId: null };

/**
 * Whether the people of its project can read the chat, asked each time `enabled` turns on. A list row or an open copy
 * may be older than a change made elsewhere, and what this says is read as who gets the chat.
 */
export function useChatProjectAccess(conversationId: string, enabled: boolean): ChatProjectAccess {
  const [state, setState] = useState<ChatProjectAccess>(LOADING);

  useEffect(() => {
    if (!enabled) return undefined;
    let current = true;
    setState(LOADING);
    // Quiet: the caller says in place that it could not be read.
    ChatApi.fetchConversation(conversationId, 1, 1, { quiet: true })
      .then(({ conversation }) => {
        if (!current) return;
        const projectId = conversation.projectId ?? null;
        setState({ projectId, access: projectId && conversation.projectVisibility === 'project' ? 'project' : 'private' });
      })
      .catch(() => {
        if (current) setState({ projectId: null, access: 'unknown' });
      });
    return () => {
      current = false;
    };
  }, [conversationId, enabled]);

  return state;
}
