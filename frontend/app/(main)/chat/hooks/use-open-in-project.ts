'use client';

import { useEffect, useState } from 'react';
import { ChatApi } from '@/chat/api';
import { movedSince, useChatStore, whereAsked } from '@/chat/store';
import { useChatOpen, useOpenProjectDetail } from '@/chat/hooks/use-project-detail';
import { chatHrefWithProject } from '@/chat/build-chat-url';
import { currentOpenSeq, useRewritesDropped } from '@/chat/chat-open';

type ChatStoreState = ReturnType<typeof useChatStore.getState>;

/** The project a loaded conversation is in, or null. An agent's chat is in none, whatever a stray field says. */
export function projectIdOf(conversation: unknown): string | null {
  const c = conversation as { projectId?: unknown; agentKey?: unknown; sessionType?: unknown } | null;
  if (!c || c.sessionType === 'agent' || (typeof c.agentKey === 'string' && c.agentKey !== '')) return null;
  return typeof c.projectId === 'string' && c.projectId.trim() ? c.projectId : null;
}

/**
 * The project the open chat is in, as learnt during this open of it (`seq`, see `useChatOpen`): null for none,
 * undefined while unknown. Its history or a check asked in this open, a move made in it, or starting the chat in it
 * decide. What an earlier open learnt is not used (the chat may have moved since, in another tab or by another
 * person), nor the address (a link can name any project). Until the address's chat is the open one, the open slot is
 * the chat being left.
 */
export function confirmedChatProject(state: ChatStoreState, conversationId: string, seq: number): string | null | undefined {
  const slot = state.activeSlotId ? state.slots[state.activeSlotId] : null;
  if (!slot || slot.convId !== conversationId || seq === 0 || slot.conversationProjectOpen !== seq) return undefined;
  return slot.conversationProjectId;
}

/**
 * How long the chat page waits, in its neutral loading state, for this open's answers about the project the address
 * names: a history, check or detail that never answers must not keep the chat away for good.
 */
export const PROJECT_VIEW_WAIT_MS = 3000;

/**
 * Which project's view the chat page and its rail show, and whether they wait for it in a neutral loading state.
 *
 * With no chat open it is the address's project (a project's home), whose name, chats and sources are drawn only
 * once this open is told the person can open it. With a chat open, the address's project shows only when this open
 * (`useChatOpen`) was told the person can open it (`useOpenProjectDetail`: an answer an earlier open got, even a
 * success, is asked again, as the person may have been removed since) and the chat is confirmed in it during this
 * open (`confirmedChatProject`). Nothing an earlier open was told carries over, a click in that project's own rail
 * included.
 *
 * While either answer is still out (`waiting`, at most PROJECT_VIEW_WAIT_MS), the page and its rail show a neutral
 * loading state: nothing of the project, no rows, not the chat's messages, no composer scoped to it. Otherwise (a
 * refusal, a failure, the chat found elsewhere, or the wait over) the plain view shows, so a chat is never drawn
 * under a project that isn't its own, nor under one this person can't open.
 */
export function useShownProject(
  conversationId: string | null,
  addressProjectId: string | null,
): { projectId: string | null; waiting: boolean } {
  const open = useChatOpen();
  const stored = useChatStore((s) => {
    if (!conversationId || !addressProjectId) return 'none';
    const slot = s.activeSlotId ? s.slots[s.activeSlotId] : null;
    if (slot?.convId !== conversationId) return 'away';
    const known = confirmedChatProject(s, conversationId, open.seq);
    if (known !== undefined) return known === addressProjectId ? 'confirmed' : 'elsewhere';
    return slot.failedLoad || slot.conversationProjectFailedOpen === open.seq ? 'failed' : 'unknown';
  });
  // The store moves before Next draws the address that leaves the chat (deleted, archived, New chat): until it does,
  // what this open last learnt for this address stands. The project's own answer still gates it (below).
  const key = `${open.seq}\n${conversationId}\n${addressProjectId}`;
  const [last, setLast] = useState({ key, source: stored });
  if (stored !== 'away' && (last.key !== key || last.source !== stored)) setLast({ key, source: stored });
  const source = stored !== 'away' ? stored : last.key === key && last.source !== 'away' ? last.source : 'unknown';
  // The same read the page and the rail make for the address's project, in this open: one request.
  const { project, unavailable } = useOpenProjectDetail(addressProjectId);
  const onHome = !conversationId && Boolean(addressProjectId);
  const shown = Boolean(addressProjectId && (onHome || (source === 'confirmed' && project)));
  const stillOut = Boolean(conversationId && addressProjectId) && !shown && !unavailable && (source === 'unknown' || source === 'confirmed');
  const [overdue, setOverdue] = useState<number | null>(null);
  useEffect(() => {
    if (!stillOut) return;
    const timer = setTimeout(() => setOverdue(open.seq), PROJECT_VIEW_WAIT_MS);
    return () => clearTimeout(timer);
  }, [stillOut, open.seq]);
  if (!addressProjectId) return { projectId: null, waiting: false };
  // A project's home: its view, which draws nothing of the project (its name, chats, sources) until this open is told
  // yes (the page and its rail read the same answer).
  if (onHome) return { projectId: addressProjectId, waiting: false };
  if (!shown) return { projectId: null, waiting: stillOut && overdue !== open.seq };
  return { projectId: addressProjectId, waiting: false };
}

/**
 * A chat whose project this open has not learnt (reopened from this tab's cache, or opened again by a new link, so its
 * history is not read again) is checked: one read of the conversation, asked in this open, says which project it is
 * in now. Only when a project is at stake: the address names one, or the chat was in one
 * when last seen. Until it answers, nothing of a project is drawn for it; if it fails, the plain view stays.
 */
/** Checks in flight, by chat and open. */
const checksAsked = new Set<string>();

export function useConfirmChatProject({
  conversationId,
  addressProjectId,
  enabled,
}: {
  /** The chat the address names: until it is the open slot's, the slot is the chat being left. */
  conversationId: string | null;
  addressProjectId: string | null;
  /** Off for an agent's chat, an embedded page, or Projects turned off. */
  enabled: boolean;
}): void {
  const { seq } = useChatOpen();
  const target = useChatStore((s) => {
    const slot = s.activeSlotId ? s.slots[s.activeSlotId] : null;
    if (!enabled || seq === 0 || !slot?.convId || slot.convId !== conversationId) return null;
    if (slot.isTemp || !slot.isInitialized || slot.failedLoad) return null;
    if (slot.conversationProjectOpen === seq || slot.conversationProjectFailedOpen === seq) return null;
    if (!addressProjectId && !slot.conversationProjectId) return null;
    return slot.convId;
  });
  useEffect(() => {
    if (!target) return;
    // Keyed by the chat and the open, not by this effect: dropping a stale project from the address turns `target`
    // off mid-check, and the answer is still this open's.
    const key = `${target}:${seq}`;
    if (checksAsked.has(key)) return;
    checksAsked.add(key);
    const asked = whereAsked();
    ChatApi.fetchConversation(target, 1, 1, { quiet: true }).then(
      (detail) => {
        checksAsked.delete(key);
        if (currentOpenSeq() === seq && !movedSince(target, asked)) useChatStore.getState().confirmChatProject(target, projectIdOf(detail.conversation), seq);
      },
      () => {
        checksAsked.delete(key);
        useChatStore.getState().chatProjectNotLearnt(target, seq);
      },
    );
  }, [target, seq]);
}

/**
 * A chat in a project opens in that project's view (its sidebar, header and composer rules) for anyone who can open
 * the project, whatever link led here: a notice, the Inbox, search, an old or pasted link. Once this open has learnt
 * where the chat is (`confirmedChatProject`; never what an earlier open learnt), the address is replaced
 * (so Back does not return to it):
 * - no project in it: the chat's project is added once its detail loads for this person (an archived one too, as
 *   its members open it from the Projects page);
 * - another project in it (a stale link after a move): dropped at once, and the chat's own added once it loads;
 * - a project, but the chat is in none (moved out): the project is dropped.
 * Someone who can't open the project stays in the plain view: nothing of it is drawn, and the one request is its
 * detail. A failed read (a 500) leaves the address as it is and grants nothing. A rewrite that another navigation
 * overtook before Next drew it (`useRewritesDropped`) is made again.
 */
export function useOpenInProject({
  conversationId,
  addressProjectId,
  enabled,
  replace,
}: {
  conversationId: string | null;
  /** The `projectId` the address names. */
  addressProjectId: string | null;
  /** Off for an agent's chat, an embedded page, or Projects turned off. */
  enabled: boolean;
  replace: (href: string) => void;
}): void {
  const { seq } = useChatOpen();
  const chatProjectId = useChatStore((s) =>
    enabled && conversationId ? confirmedChatProject(s, conversationId, seq) : undefined,
  );
  // Asked once per open: a project refused during it is not asked again, nor one gone here (deleted or left in this
  // tab). What an earlier open was told, a success or a refusal, is asked again: the person may have been removed or
  // added since.
  const candidate = typeof chatProjectId === 'string' && chatProjectId !== addressProjectId ? chatProjectId : null;
  const { project } = useOpenProjectDetail(candidate);
  const dropped = useRewritesDropped();

  useEffect(() => {
    if (chatProjectId === undefined || chatProjectId === addressProjectId) return;
    // A chat in no project, or in another project than the address names: that project goes now, whatever the
    // chat's own answers. The chat's own project is added only once this open was told this person can open it.
    const next = chatProjectId !== null && project ? chatProjectId : null;
    if (next === addressProjectId) return;
    replace(chatHrefWithProject(window.location.search, next));
  }, [chatProjectId, addressProjectId, project, replace, dropped]);
}
