import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';

let belowDesktop = false;
vi.mock('@/lib/hooks/use-is-mobile', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/hooks/use-is-mobile')>()),
  useIsBelowDesktop: () => belowDesktop,
}));

// The server's copy of the person's choices, as GET/PATCH /api/v1/users/me/chat-panel keep it.
let server = { openByDefault: false, introSeen: false };
const patches: unknown[] = [];
let refuse = false;
let unreadable = false;
vi.mock('@/lib/api', () => ({
  apiClient: {
    get: vi.fn(async () => {
      if (unreadable) throw new Error('unreachable');
      return { data: { ...server } };
    }),
    patch: vi.fn(async (_url: string, change: Partial<typeof server>) => {
      if (refuse) throw new Error('refused');
      patches.push(change);
      server = { ...server, ...change };
      return { data: { ...server } };
    }),
  },
}));

import { apiClient } from '@/lib/api';
import { clearSessionCache } from '@/lib/api/session-cache';
import { chatExtension } from '@/config';
import { useChatStore } from '../../../store';
import { useAnswerPanelStore, useColumnOpensPerChat, setPanelOpen } from '../answer-panel-store';
import { hasFinishedAnswer, usePanelPreferenceStore, usePanelStart } from '../panel-preference';
import { ChatPanelSection } from '@/app/(main)/workspace/profile/components/chat-panel-section';

const initialChatState = useChatStore.getState();
const question = (id: string) => ({ id, role: 'user' as const, content: [{ type: 'text' as const, text: 'What is open?' }] });
const answer = (id: string) => ({ id, role: 'assistant' as const, content: [{ type: 'text' as const, text: 'This.' }] });
/** A reply that failed: the error row the chat keeps in the answer's place (`metadata.custom.failed`). */
const failed = (id: string) => ({ ...answer(id), metadata: { custom: { failed: true } } });

/** A chat as the page holds it: the column reset on leaving it, and its start applied. */
function useChat(slotId: string) {
  useColumnOpensPerChat(slotId);
  usePanelStart(slotId);
}

function newChat(convId: string | null): string {
  return useChatStore.getState().createSlot(convId);
}
const update = (slotId: string, patch: Parameters<ReturnType<typeof useChatStore.getState>['updateSlot']>[1]) =>
  act(() => useChatStore.getState().updateSlot(slotId, patch));
const open = () => useAnswerPanelStore.getState().panelOpen === true;
const loaded = () => waitFor(() => expect(usePanelPreferenceStore.getState().pref).not.toBeNull());

beforeEach(() => {
  belowDesktop = false;
  refuse = false;
  unreadable = false;
  server = { openByDefault: false, introSeen: false };
  patches.length = 0;
  // A sign-out: the next person reads their own choices afresh.
  clearSessionCache();
  useChatStore.setState(initialChatState, true);
  useAnswerPanelStore.setState({ panelOpen: undefined });
});
afterEach(() => cleanup());

describe('hasFinishedAnswer', () => {
  it('counts an answer once it has finished, or while a later one streams', () => {
    expect(hasFinishedAnswer(undefined)).toBe(false);
    expect(hasFinishedAnswer({ messages: [question('q')], isStreaming: false })).toBe(false);
    expect(hasFinishedAnswer({ messages: [question('q'), answer('a')], isStreaming: true })).toBe(false);
    expect(hasFinishedAnswer({ messages: [question('q'), answer('a')], isStreaming: false })).toBe(true);
    expect(hasFinishedAnswer({ messages: [question('q'), answer('a'), question('q2'), answer('a2')], isStreaming: true })).toBe(true);
  });

  it('never counts a failed reply as an answer, whether just sent or read back from the chat', () => {
    expect(hasFinishedAnswer({ messages: [question('q'), failed('a')], isStreaming: false })).toBe(false);
    expect(hasFinishedAnswer({ messages: [question('q'), failed('a'), question('q2'), answer('a2')], isStreaming: false })).toBe(true);
  });

  it('counts a run on the server, a durable run or a stop under way as still running', () => {
    const one = [question('q'), answer('a')];
    expect(hasFinishedAnswer({ messages: one, isStreaming: false, remoteRunInProgress: true })).toBe(false);
    expect(hasFinishedAnswer({ messages: one, isStreaming: false, durableRun: { runId: 'r' } as never })).toBe(false);
    expect(hasFinishedAnswer({ messages: one, isStreaming: false, stopping: true })).toBe(false);
  });
});

describe('usePanelStart', () => {
  it('opens once, on the first finished answer, records it, and never again: not in the next chat nor after a reload', async () => {
    const first = newChat('c1');
    const { rerender, unmount } = renderHook(({ id }) => useChat(id), { initialProps: { id: first } });
    await loaded();
    update(first, { messages: [question('q1')], isStreaming: true });
    update(first, { messages: [question('q1'), answer('a1')], isStreaming: true });
    expect(open()).toBe(false);
    update(first, { isStreaming: false });
    expect(open()).toBe(true);
    expect(patches).toEqual([{ introSeen: true }]);

    // The next chat, already answered, starts shut.
    const second = newChat('c2');
    update(second, { messages: [question('q'), answer('a')] });
    rerender({ id: second });
    expect(open()).toBe(false);

    // A reload: the server says it was seen.
    unmount();
    clearSessionCache();
    renderHook(() => useChat(second));
    await loaded();
    expect(open()).toBe(false);
    expect(patches).toEqual([{ introSeen: true }]);
  });

  it('a failed first reply neither opens the panel nor uses up the intro', async () => {
    const slot = newChat('c1');
    update(slot, { messages: [question('q'), failed('a')] });
    renderHook(() => useChat(slot));
    await loaded();
    expect(open()).toBe(false);
    expect(patches).toEqual([]);
  });

  it('a first read that failed is tried again in the next chat, with the view still mounted', async () => {
    unreadable = true;
    const first = newChat('c1');
    const { rerender } = renderHook(({ id }) => useChat(id), { initialProps: { id: first } });
    await waitFor(() => expect(apiClient.get).toHaveBeenCalled());
    await act(async () => undefined);
    expect(usePanelPreferenceStore.getState().pref).toBeNull();
    unreadable = false;
    const second = newChat('c2');
    update(second, { messages: [question('q'), answer('a')] });
    rerender({ id: second });
    await loaded();
    await waitFor(() => expect(open()).toBe(true));
  });

  it('opens on a chat that already has an answer, when that is the first one seen', async () => {
    const slot = newChat('c1');
    update(slot, { messages: [question('q'), answer('a')] });
    renderHook(() => useChat(slot));
    await waitFor(() => expect(open()).toBe(true));
    expect(server.introSeen).toBe(true);
  });

  it('starts shut by default once the intro is seen', async () => {
    server.introSeen = true;
    const slot = newChat('c1');
    update(slot, { messages: [question('q'), answer('a')] });
    renderHook(() => useChat(slot));
    await loaded();
    expect(open()).toBe(false);
    expect(patches).toEqual([]);
  });

  it('with the setting on, starts open in every chat with a question; off again, shut', async () => {
    server = { openByDefault: true, introSeen: true };
    const first = newChat('c1');
    const { rerender } = renderHook(({ id }) => useChat(id), { initialProps: { id: first } });
    await loaded();
    // A new chat has nothing to show yet.
    expect(open()).toBe(false);
    update(first, { messages: [question('q')], isStreaming: true });
    expect(open()).toBe(true);

    const second = newChat('c2');
    update(second, { messages: [question('q'), answer('a')] });
    rerender({ id: second });
    expect(open()).toBe(true);

    act(() => usePanelPreferenceStore.setState({ pref: { openByDefault: false, introSeen: true } }));
    const third = newChat('c3');
    update(third, { messages: [question('q'), answer('a')] });
    rerender({ id: third });
    expect(open()).toBe(false);
  });

  it('opens nothing below 1024 px and records nothing, so the intro waits for a wide screen', async () => {
    belowDesktop = true;
    const slot = newChat('c1');
    update(slot, { messages: [question('q'), answer('a')] });
    const { rerender } = renderHook(() => useChat(slot));
    await loaded();
    expect(open()).toBe(false);
    expect(patches).toEqual([]);

    belowDesktop = false;
    rerender();
    expect(open()).toBe(true);
    expect(patches).toEqual([{ introSeen: true }]);
  });

  it('with the setting on, opens nothing below 1024 px either', async () => {
    server = { openByDefault: true, introSeen: true };
    belowDesktop = true;
    const slot = newChat('c1');
    update(slot, { messages: [question('q'), answer('a')] });
    renderHook(() => useChat(slot));
    await loaded();
    expect(open()).toBe(false);
  });

  it('with the setting on, stays open when a new chat gets its id and a view keyed by it starts afresh', async () => {
    server = { openByDefault: true, introSeen: true };
    const slot = newChat(null);
    // As a shared chat's view does: the panel starts afresh per conversation id.
    renderHook(() => {
      const convId = useChatStore((s) => s.slots[slot]?.convId ?? null);
      useColumnOpensPerChat(convId);
      usePanelStart(slot);
    });
    await loaded();
    update(slot, { messages: [question('q')], isStreaming: true });
    expect(open()).toBe(true);
    update(slot, { convId: 'c-new' });
    expect(open()).toBe(true);
  });

  it('with the setting on, starts open in a chat whose only question is in a slot shown inside it', async () => {
    server = { openByDefault: true, introSeen: true };
    // A slot shown inside the chat (an extension's thread): its host is the chat's own slot.
    const hosts = new Map<string, string>();
    const hostOf = vi.spyOn(chatExtension.slot, 'hostOf').mockImplementation((slot) => hosts.get(slot.convId ?? ''));
    try {
      const chat = newChat('c1');
      const inside = newChat('t1');
      hosts.set('t1', chat);
      renderHook(() => useChat(chat));
      await loaded();
      expect(open()).toBe(false);
      update(inside, { messages: [question('q'), answer('a')] });
      expect(open()).toBe(true);
    } finally {
      hostOf.mockRestore();
    }
  });

  it('opens the intro on the first finished answer in a slot shown inside the chat', async () => {
    const hosts = new Map<string, string>();
    const hostOf = vi.spyOn(chatExtension.slot, 'hostOf').mockImplementation((slot) => hosts.get(slot.convId ?? ''));
    try {
      const chat = newChat('c1');
      const inside = newChat('t1');
      hosts.set('t1', chat);
      renderHook(() => useChat(chat));
      await loaded();
      update(inside, { messages: [question('q'), answer('a')] });
      expect(open()).toBe(true);
      expect(patches).toEqual([{ introSeen: true }]);
    } finally {
      hostOf.mockRestore();
    }
  });

  it('a slot shown inside another chat does not open this one', async () => {
    server = { openByDefault: true, introSeen: true };
    const hosts = new Map<string, string>();
    const hostOf = vi.spyOn(chatExtension.slot, 'hostOf').mockImplementation((slot) => hosts.get(slot.convId ?? ''));
    try {
      const chat = newChat('c1');
      const other = newChat('c2');
      const inside = newChat('t1');
      hosts.set('t1', other);
      renderHook(() => useChat(chat));
      await loaded();
      update(inside, { messages: [question('q'), answer('a')] });
      expect(open()).toBe(false);
    } finally {
      hostOf.mockRestore();
    }
  });

  it("keeps the reader's own close in that chat while answers stream in", async () => {
    server = { openByDefault: true, introSeen: true };
    const slot = newChat('c1');
    update(slot, { messages: [question('q')], isStreaming: true });
    renderHook(() => useChat(slot));
    await waitFor(() => expect(open()).toBe(true));
    act(() => setPanelOpen(false));
    update(slot, { messages: [question('q'), answer('a')], isStreaming: false });
    update(slot, { messages: [question('q'), answer('a'), question('q2')], isStreaming: true });
    update(slot, { messages: [question('q'), answer('a'), question('q2'), answer('a2')], isStreaming: false });
    expect(open()).toBe(false);
  });

  it('a reader who shut the panel before the first answer keeps it shut; the intro is then counted as seen', async () => {
    const slot = newChat('c1');
    update(slot, { messages: [question('q')], isStreaming: true });
    renderHook(() => useChat(slot));
    await loaded();
    act(() => setPanelOpen(false));
    update(slot, { messages: [question('q'), answer('a')], isStreaming: false });
    expect(open()).toBe(false);
    expect(patches).toEqual([{ introSeen: true }]);
  });
});

describe('ChatPanelSection', () => {
  const toggle = () => screen.getByRole('switch', { name: 'Show the Context panel by default' });

  it('is off by default, and turns the setting on and off on the server', async () => {
    render(<Theme><ChatPanelSection /></Theme>);
    await waitFor(() => expect(toggle().hasAttribute('disabled')).toBe(false));
    expect(toggle().getAttribute('aria-checked')).toBe('false');
    fireEvent.click(toggle());
    await waitFor(() => expect(toggle().getAttribute('aria-checked')).toBe('true'));
    expect(server.openByDefault).toBe(true);
    fireEvent.click(toggle());
    await waitFor(() => expect(toggle().getAttribute('aria-checked')).toBe('false'));
    expect(patches).toEqual([{ openByDefault: true }, { openByDefault: false }]);
  });

  it('stays enabled while it saves, so a keyboard user keeps their place on it; a change meanwhile is not sent', async () => {
    render(<Theme><ChatPanelSection /></Theme>);
    await waitFor(() => expect(toggle().hasAttribute('disabled')).toBe(false));
    toggle().focus();
    fireEvent.click(toggle());
    expect(toggle().hasAttribute('disabled')).toBe(false);
    expect(document.activeElement).toBe(toggle());
    fireEvent.click(toggle());
    await waitFor(() => expect(toggle().getAttribute('aria-checked')).toBe('true'));
    expect(patches).toEqual([{ openByDefault: true }]);
  });

  it('says so when the setting cannot be read, and Try again reads it', async () => {
    unreadable = true;
    usePanelPreferenceStore.setState({ pref: null });
    render(<Theme><ChatPanelSection /></Theme>);
    expect((await screen.findByRole('alert')).textContent).toBe("Couldn't load this setting.");
    expect(toggle().hasAttribute('disabled')).toBe(true);
    unreadable = false;
    server = { openByDefault: true, introSeen: false };
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await waitFor(() => expect(toggle().hasAttribute('disabled')).toBe(false));
    expect(toggle().getAttribute('aria-checked')).toBe('true');
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('says so when the server refuses, and keeps the switch as it was', async () => {
    refuse = true;
    render(<Theme><ChatPanelSection /></Theme>);
    await waitFor(() => expect(toggle().hasAttribute('disabled')).toBe(false));
    fireEvent.click(toggle());
    expect(await screen.findByRole('alert')).toBeTruthy();
    expect(toggle().getAttribute('aria-checked')).toBe('false');
  });
});
