'use client';

import { useEffect } from 'react';
import { create } from 'zustand';
import { apiClient } from '@/lib/api';
import { captureSession, onSessionEnd } from '@/lib/api/session-cache';
import { useIsBelowDesktop } from '@/lib/hooks/use-is-mobile';
import { chatExtension } from '@/config';
import { useChatStore } from '../../store';
import type { ChatSlot } from '../../types';
import { setPanelOpen, useAnswerPanelStore } from './answer-panel-store';

/** The person's own context-panel choices, kept on the server so they follow them across browsers. */
export interface ChatPanelPreference {
  /** The panel starts open in every chat with something to show; off by default. */
  openByDefault: boolean;
  /** The panel has opened once by itself, so the person knows it is there. */
  introSeen: boolean;
}

const PREFERENCE_URL = '/api/v1/users/me/chat-panel';

/** Null until read: with none, the panel opens only by hand. */
export const usePanelPreferenceStore = create<{ pref: ChatPanelPreference | null }>(() => ({ pref: null }));

const preferenceOf = (data: unknown): ChatPanelPreference => {
  const value = (typeof data === 'object' && data !== null ? data : {}) as Partial<ChatPanelPreference>;
  return { openByDefault: value.openByDefault === true, introSeen: value.introSeen === true };
};

let loading: Promise<void> | null = null;

/** Read once per session; a failed read is tried again on the next chat. */
export function loadPanelPreference(): Promise<void> {
  // A read that lands after a sign-out belongs to the person who left.
  const live = captureSession();
  loading ??= apiClient
    .get(PREFERENCE_URL, { suppressErrorToast: true })
    .then(({ data }) => {
      if (live()) usePanelPreferenceStore.setState({ pref: preferenceOf(data) });
    })
    .catch(() => {
      loading = null;
    });
  return loading;
}

/** An intro seen here stays seen, whatever an answer written before it says. */
function keep(data: unknown): void {
  const next = preferenceOf(data);
  const seen = usePanelPreferenceStore.getState().pref?.introSeen === true;
  usePanelPreferenceStore.setState({ pref: { ...next, introSeen: next.introSeen || seen } });
}

/** The settings switch. Throws when the server refuses, leaving the choice as it was. */
export async function setOpenByDefault(openByDefault: boolean): Promise<void> {
  const { data } = await apiClient.patch(PREFERENCE_URL, { openByDefault }, { suppressErrorToast: true });
  keep(data);
}

function markIntroSeen(): void {
  const pref = usePanelPreferenceStore.getState().pref;
  if (pref) usePanelPreferenceStore.setState({ pref: { ...pref, introSeen: true } });
  // shortcut: a failed write shows the intro once more in a later session; it only opens the panel, so no retry.
  void apiClient.patch(PREFERENCE_URL, { introSeen: true }, { suppressErrorToast: true }).catch(() => undefined);
}

onSessionEnd(() => {
  loading = null;
  usePanelPreferenceStore.setState({ pref: null });
});

type RunState = Pick<ChatSlot, 'messages' | 'isStreaming' | 'durableRun' | 'remoteRunInProgress' | 'stopping'>;

/** A reply that failed: the error row a chat keeps in the answer's place, just sent or read back. */
const failedReply = (m: ChatSlot['messages'][number]): boolean =>
  (m.metadata?.custom as { failed?: unknown } | undefined)?.failed === true;

/**
 * A finished answer is on screen: one while another still runs, or one with nothing running. A run may stream here,
 * run on the server, or be stopping; any of them leaves the newest answer unfinished. A failed reply is no answer.
 */
export function hasFinishedAnswer(slot: Partial<RunState> | undefined): boolean {
  const answers = slot?.messages?.filter((m) => m.role === 'assistant' && !failedReply(m)).length ?? 0;
  const running = Boolean(slot?.isStreaming || slot?.durableRun || slot?.remoteRunInProgress || slot?.stopping);
  return answers > (running ? 1 : 0);
}

/** The chat's own slot and every slot shown inside it (`chatExtension.slot.hostOf`). */
export function chatSlotsOf(slots: Readonly<Record<string, ChatSlot>>, slotId: string | null | undefined): ChatSlot[] {
  if (!slotId) return [];
  const own = slots[slotId];
  const inside = Object.values(slots).filter((slot) => slot !== own && chatExtension.slot.hostOf(slot) === slotId);
  return own ? [own, ...inside] : inside;
}

/**
 * How a chat's panel starts, once the reader's choices are read: open with the setting on, once the chat has a
 * question (in its own slot or one shown inside it); else shut, but for the one-time intro on the first finished
 * answer the reader sees, which is then recorded. Only while the reader has not opened or shut it in this chat, so
 * their own choice always wins. Below 1024 px the panel is not drawn beside the chat: nothing opens there and the
 * intro waits for a wide screen.
 */
export function usePanelStart(slotId: string | null | undefined): void {
  const wide = !useIsBelowDesktop();
  const pref = usePanelPreferenceStore((s) => s.pref);
  // A question asked in a slot shown inside this chat (an extension's thread) counts as the chat's own.
  const asked = useChatStore((s) => chatSlotsOf(s.slots, slotId).some((slot) => slot.messages.some((m) => m.role === 'user')));
  const answered = useChatStore((s) => chatSlotsOf(s.slots, slotId).some(hasFinishedAnswer));
  // A new chat gets its id on its first send; a view keyed by that id starts the panel afresh then, so apply again.
  const convId = useChatStore((s) => (slotId ? s.slots[slotId]?.convId : undefined) ?? null);

  // Read once; a read that failed is tried again when the chat changes, as the view stays mounted across chats.
  useEffect(() => {
    void loadPanelPreference();
  }, [slotId]);

  useEffect(() => {
    if (!wide || !pref || !slotId) return;
    const chosen = useAnswerPanelStore.getState().panelOpen !== undefined;
    if (pref.openByDefault) {
      if (asked && !chosen) setPanelOpen(true);
      return;
    }
    if (pref.introSeen || !answered) return;
    if (!chosen) setPanelOpen(true);
    markIntroSeen();
  }, [slotId, convId, wide, pref, asked, answered]);
}
