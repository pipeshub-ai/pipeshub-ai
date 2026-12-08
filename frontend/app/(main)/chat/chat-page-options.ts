'use client';

import { createContext, useContext } from 'react';

/** How the chat page is shown. The app's `/chat/` page uses the defaults. */
export interface ChatPageOptions {
  /**
   * The page runs inside another site's frame, on its own route: it leaves the address
   * bar alone (a chat is not reopened from the URL there), and leaves out what belongs
   * to the app around it: agents, projects, the sidebar, chat search and history,
   * sharing and the footer links.
   */
  embedded: boolean;
  /** The name in the greeting, when the page has no user profile of its own to read it from. */
  viewerName?: string;
}

const DEFAULT_OPTIONS: ChatPageOptions = { embedded: false };

export const ChatPageOptionsContext = createContext<ChatPageOptions>(DEFAULT_OPTIONS);

export const useChatPageOptions = (): ChatPageOptions => useContext(ChatPageOptionsContext);
