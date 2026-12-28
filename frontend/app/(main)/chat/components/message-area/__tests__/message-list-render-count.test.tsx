/**
 * Which rows of a chat draw again when its messages change: the ones that changed. The runtime builds the thread anew
 * each time, so this runs on the real one, set up as the chat page does it.
 */
import React, { useMemo } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, render } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { AssistantRuntimeProvider, useExternalStoreRuntime, type ThreadMessageLike } from '@assistant-ui/react';
import '@/lib/__tests__/test-i18n';

const drawn = vi.hoisted(() => [] as string[]);
const router = vi.hoisted(() => ({ push: () => {}, replace: () => {} }));
vi.mock('next/navigation', () => ({ useRouter: () => router }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false, useIsBelowDesktop: () => false }));
vi.mock('../chat-response', async () => {
  const { useThreadIsActive } = await import('../../../hooks/use-thread-owner');
  return {
    // Memoised as the real one is, and it listens to whose thread it is in, as parts of the real one do.
    ChatResponse: React.memo(function Row({ rowId, streamingContent }: { rowId: string; streamingContent?: string }) {
      useThreadIsActive();
      drawn.push(rowId);
      return <p>{streamingContent}</p>;
    }),
  };
});

import { MessageList } from '../message-list';
import { useChatStore } from '../../../store';
import { buildExternalStoreConfig } from '../../../runtime';
import type { ChatSlot } from '../../../types';

const turn = (n: number): ThreadMessageLike[] => [
  { id: `q${n}`, role: 'user', content: [{ type: 'text', text: `question ${n}` }], metadata: { custom: { createdAt: '2026-10-17T09:00:00.000Z' } } },
  { id: `a${n}`, role: 'assistant', content: [{ type: 'text', text: `answer ${n}` }], metadata: { custom: { messageId: `a${n}`, citationMaps: { citations: {}, sources: {}, sourcesOrder: [], citationsOrder: {} } } } },
];
const turns = (from: number, to: number) => Array.from({ length: to - from + 1 }, (_, i) => turn(from + i)).flat();

function Page() {
  const slotId = useChatStore((s) => s.activeSlotId);
  const messages = useChatStore((s) => (s.activeSlotId ? s.slots[s.activeSlotId]?.messages : undefined));
  const isStreaming = useChatStore((s) => (s.activeSlotId ? s.slots[s.activeSlotId]?.isStreaming : false));
  // As the chat page: the config reads the store itself; these only say when to build it again.
  const config = useMemo(() => buildExternalStoreConfig(slotId), [slotId, messages, isStreaming]);
  return (
    <AssistantRuntimeProvider runtime={useExternalStoreRuntime(config)}>
      <Theme>
        <MessageList />
      </Theme>
    </AssistantRuntimeProvider>
  );
}

let slotId = '';
/** What `patch` makes draw, each row once. */
async function drawnBy(patch: Partial<ChatSlot>): Promise<string[]> {
  drawn.length = 0;
  await act(async () => useChatStore.getState().updateSlot(slotId, patch));
  return [...new Set(drawn)];
}

beforeEach(async () => {
  // jsdom has none.
  Element.prototype.scrollTo = () => {};
  drawn.length = 0;
  slotId = useChatStore.getState().createSlot('conv-1');
  useChatStore.getState().updateSlot(slotId, {
    messages: turns(11, 20), hasLoaded: true, isInitialized: true,
    messagePagination: { currentPage: 1, hasOlderMessages: true, isLoadingOlder: true },
  });
  useChatStore.getState().setActiveSlot(slotId);
  await act(async () => void render(<Page />));
  expect(new Set(drawn).size).toBe(10);
});
afterEach(() => {
  cleanup();
  useChatStore.setState(useChatStore.getInitialState(), true);
});

describe('the rows that draw', () => {
  it('when older messages come in: only those', async () => {
    expect(await drawnBy({ messages: structuredClone(turns(7, 20)), drawnFrom: 'q9' })).toEqual(['a9', 'a10']);
    expect(await drawnBy({ drawnFrom: undefined })).toEqual(['a7', 'a8']);
  });

  it('when a question is asked, its answer is written, and it ends: the new row, and the last one before it', async () => {
    const asked: ThreadMessageLike[] = [{ role: 'user', content: [{ type: 'text', text: 'And now?' }] }, { id: 'live', role: 'assistant', content: [{ type: 'text', text: '' }] }];
    expect(await drawnBy({ messages: [...turns(11, 20), ...asked], isStreaming: true, streamingQuestion: 'And now?', streamingAssistantId: 'live' })).toEqual(['a20', 'live']);
    expect(await drawnBy({ streamingContent: 'Now' })).toEqual(['live']);
    expect(await drawnBy({ streamingContent: 'Now this' })).toEqual(['live']);
    expect(await drawnBy({ messages: structuredClone(turns(11, 21)), isStreaming: false, streamingContent: '' })).toEqual(['a21']);
  });
});
