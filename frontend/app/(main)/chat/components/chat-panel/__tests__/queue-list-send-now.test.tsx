/**
 * The queue list's Send now: each waiting question of a running durable task has a button that hands it to the task
 * midway, the answer going on. It shows only while such a task of this tab runs, never on a refused question.
 */
import React from 'react';
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { render, screen, cleanup, fireEvent, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';

const stopped = vi.hoisted(() => ({ calls: [] as string[] }));
const steered = vi.hoisted(() => ({ calls: [] as string[] }));

const config = vi.hoisted(() => ({ chatExtension: null as unknown, chatSlots: null as unknown }));
vi.mock('@/config', () => ({
  useAuthStore: { getState: () => ({}) },
  logoutAndRedirect: vi.fn(),
  get chatExtension() {
    return config.chatExtension;
  },
  get chatSlots() {
    return config.chatSlots;
  },
}));
vi.mock('@/app/(main)/chat/steering', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/app/(main)/chat/steering')>()),
  steerRunningTask: (_slotId: string, query: string) => {
    steered.calls.push(query);
    return Promise.resolve({ status: 'queued', messageSeq: 3 });
  },
}));
vi.mock('@/app/(main)/chat/streaming', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/app/(main)/chat/streaming')>()),
  cancelStreamForSlot: (slotId: string) => {
    stopped.calls.push(slotId);
  },
}));

const { defaultChatExtension, defaultChatSlots } = await import('../../../chat-extension');
config.chatExtension = defaultChatExtension;
config.chatSlots = defaultChatSlots;
const { QueueList } = await import('../queue-list');
const { useChatStore } = await import('@/chat/store');
const { queueOf, queueSend, requeueFirst } = await import('@/chat/utils/queued-send');

const initialChat = useChatStore.getState();

const DURABLE = { agentId: null, sessionId: 's1', runId: 'run-1' };

function chatWithQueue(queries: string[], patch: Record<string, unknown> = { isStreaming: true, durableRun: DURABLE }) {
  const store = useChatStore.getState();
  const slotId = store.createSlot('conv-1');
  store.updateSlot(slotId, { isInitialized: true, isOwner: true, ...patch });
  store.setActiveSlot(slotId);
  for (const query of queries) queueSend(slotId, { query });
  return slotId;
}

const mount = (slotId: string) =>
  render(
    <Theme>
      <QueueList slotId={slotId} />
    </Theme>,
  );

const rows = () => screen.getAllByTestId('queued-row');
const queries = (slotId: string) => queueOf(useChatStore.getState().slots[slotId]).map((q) => q.query);

beforeEach(() => {
  stopped.calls.length = 0;
  steered.calls.length = 0;
  window.sessionStorage.clear();
  useChatStore.setState({ ...initialChat, slots: {}, activeSlotId: null, pendingConversations: {}, conversations: [] });
});
afterEach(cleanup);

describe('QueueList — Send now', () => {
  it('has a Send now button on each waiting question while the answer streams', () => {
    const slotId = chatWithQueue(['first', 'second']);
    mount(slotId);

    expect(rows().map((row) => within(row).queryByRole('button', { name: 'Send now' }) !== null)).toEqual([true, true]);
  });

  it('hands the question to the running task without stopping it, and takes it off the queue', () => {
    const slotId = chatWithQueue(['first', 'second', 'third']);
    mount(slotId);

    fireEvent.click(within(rows()[2]).getByRole('button', { name: 'Send now' }));

    expect(stopped.calls).toEqual([]);
    expect(steered.calls).toEqual(['third']);
    expect(queries(slotId)).toEqual(['first', 'second']);
  });

  it('says which keys do the same', () => {
    const slotId = chatWithQueue(['first']);
    mount(slotId);

    expect(within(rows()[0]).getByRole('button', { name: 'Send now' }).getAttribute('title')).toBe(
      'Send now (Ctrl+X, then Ctrl+S)',
    );
  });

  it('on a classic answer: a plain question can go now, one with sources shows why it cannot', () => {
    const slotId = chatWithQueue([], { isStreaming: true, durableRun: null, runId: 'run-1' });
    queueSend(slotId, { query: 'plain question' });
    queueSend(slotId, { query: 'with a source', mentionIds: ['kb-1'] } as never);
    mount(slotId);

    expect(within(rows()[0]).getByRole('button', { name: 'Send now' })).toBeTruthy();
    expect(within(rows()[1]).queryByRole('button', { name: 'Send now' })).toBeNull();
    const held = within(rows()[1]).getByTestId('queued-send-now-after');
    expect(held.hasAttribute('disabled')).toBe(true);
    expect(held.getAttribute('aria-label')).toBe('Files, sources and commands go out after the answer');
  });

  it('is not offered on a classic answer, which cannot read a message midway', () => {
    const slotId = chatWithQueue(['first'], { isStreaming: true, durableRun: null });
    mount(slotId);
    expect(screen.queryByRole('button', { name: 'Send now' })).toBeNull();
  });

  it('is not offered with no answer running, since the queue sends by itself, nor while one is being stopped', () => {
    const slotId = chatWithQueue(['first'], { isStreaming: false });
    mount(slotId);
    expect(screen.queryByRole('button', { name: 'Send now' })).toBeNull();

    cleanup();
    const stopping = chatWithQueue(['again'], { isStreaming: true, stopping: true, durableRun: DURABLE });
    mount(stopping);
    expect(screen.queryByRole('button', { name: 'Send now' })).toBeNull();
  });

  it('is not offered on a refused question, which has Retry instead; the others keep it', () => {
    const slotId = chatWithQueue(['refused', 'waiting']);
    requeueFirst(slotId, queueOf(useChatStore.getState().slots[slotId])[0], 'Not allowed.');
    mount(slotId);

    expect(within(rows()[0]).queryByRole('button', { name: 'Send now' })).toBeNull();
    expect(within(rows()[0]).getByRole('button', { name: 'Retry' })).toBeTruthy();
    expect(within(rows()[1]).getByRole('button', { name: 'Send now' })).toBeTruthy();
  });

  it('leaves Edit and Remove as they were', () => {
    const slotId = chatWithQueue(['first']);
    mount(slotId);

    const row = rows()[0];
    expect(within(row).getByRole('button', { name: 'Edit' })).toBeTruthy();
    fireEvent.click(within(row).getByRole('button', { name: 'Remove from queue' }));
    expect(queries(slotId)).toEqual([]);
    expect(stopped.calls).toEqual([]);
  });

  it('appears as soon as a task starts, and goes once Stop is pressed', () => {
    const slotId = chatWithQueue(['first'], { isStreaming: false, durableRun: DURABLE });
    mount(slotId);
    expect(screen.queryByRole('button', { name: 'Send now' })).toBeNull();

    React.act(() => useChatStore.getState().updateSlot(slotId, { isStreaming: true }));
    expect(screen.getByRole('button', { name: 'Send now' })).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'Send now' }));
    React.act(() => useChatStore.getState().updateSlot(slotId, { stopping: true }));
    expect(screen.queryByRole('button', { name: 'Send now' })).toBeNull();
  });
});
