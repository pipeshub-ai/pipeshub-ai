import { useChatStore } from './store';

/**
 * Build `/chat/` URLs with optional agent and conversation query params.
 * Uses trailing slash to match existing history.replaceState usage on the chat page.
 */
export function buildChatHref(options: {
  agentId?: string | null;
  conversationId?: string | null;
  /** Ignored when `agentId` is set — a thread can't be scoped to both an agent and a project. */
  projectId?: string | null;
  /** A new chat of the assistant's that changes this dashboard. Ignored with `agentId` or `conversationId`. */
  dashboardId?: string | null;
  /** Open the chat scrolled to this message instead of the latest. Needs `conversationId`. */
  messageId?: string | null;
}): string {
  const q = new URLSearchParams();
  if (options.agentId) q.set('agentId', options.agentId);
  else if (options.projectId) q.set('projectId', options.projectId);
  if (options.conversationId) {
    q.set('conversationId', options.conversationId);
    if (options.messageId) q.set('messageId', options.messageId);
  } else if (options.dashboardId && !options.agentId) q.set('dashboardId', options.dashboardId);
  const qs = q.toString();
  return qs ? `/chat/?${qs}` : '/chat/';
}

const CHAT_HREF_PARAMS = new Set(['agentId', 'projectId', 'conversationId', 'messageId', 'dashboardId']);

/**
 * The chat page's address (`search`, as `window.location.search`) with its project set, replaced or removed
 * (`null`). Every other param (`orgId`, a panel's) stays. An agent's chat keeps its agent and gets no project.
 */
export function chatHrefWithProject(search: string, projectId: string | null): string {
  const current = new URLSearchParams(search);
  const href = buildChatHref({
    agentId: current.get('agentId'),
    projectId,
    conversationId: current.get('conversationId'),
    messageId: current.get('messageId'),
    dashboardId: current.get('dashboardId'),
  });
  const q = new URLSearchParams(href.split('?')[1] ?? '');
  current.forEach((value, key) => {
    if (!CHAT_HREF_PARAMS.has(key)) q.append(key, value);
  });
  const qs = q.toString();
  return qs ? `/chat/?${qs}` : '/chat/';
}

/**
 * New chat inside an agent: clear the visible slot (background streams keep running),
 * sync URL. `router.replace` + replaceState avoids a no-op when the URL is unchanged.
 */
export function openFreshAgentChat(agentId: string, router: { replace: (href: string) => void }): void {
  useChatStore.getState().clearActiveSlot();
  const href = buildChatHref({ agentId });
  if (typeof window !== 'undefined') {
    window.history.replaceState(null, '', href);
  }
  router.replace(href);
}

/** Same as {@link openFreshAgentChat}, scoped to a project instead of an agent. */
export function openFreshProjectChat(
  projectId: string,
  router: { replace: (href: string) => void }
): void {
  useChatStore.getState().clearActiveSlot();
  const href = buildChatHref({ projectId });
  if (typeof window !== 'undefined') {
    window.history.replaceState(null, '', href);
  }
  router.replace(href);
}
