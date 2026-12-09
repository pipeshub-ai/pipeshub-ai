/**
 * A question that parks the run must not drop trail parts still waiting in the
 * throttled flush: no later flush comes, so the card would show without its
 * activity box.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import type { useChatStore as UseChatStoreType } from '../store';
import type { ChatApi as ChatApiType } from '../api';
import type { ChatSlot } from '../types';

// Same Storage stub as streaming-stop.test.ts: Node's global localStorage
// crashes the import-time auth hydration pulled in via `@/lib/api`.
if (typeof window !== 'undefined') {
  const backing = new Map<string, string>();
  Object.defineProperty(window, 'localStorage', {
    configurable: true,
    value: {
      getItem: (key: string) => (backing.has(key) ? (backing.get(key) as string) : null),
      setItem: (key: string, value: string) => backing.set(key, String(value)),
      removeItem: (key: string) => backing.delete(key),
      clear: () => backing.clear(),
      key: (index: number) => Array.from(backing.keys())[index] ?? null,
      get length() {
        return backing.size;
      },
    },
  });
}

vi.mock('@/lib/api', () => ({
  apiClient: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
  streamSSERequest: vi.fn(),
}));

const { useChatStore } = (await import('../store')) as unknown as { useChatStore: typeof UseChatStoreType };
const { ChatApi } = (await import('../api')) as unknown as { ChatApi: typeof ChatApiType };
const { streamMessageForSlot, streamRegenerateForSlot } = await import('../streaming');

const SLOT_ID = 'slot-ask-flush';

function seedSlot(overrides: Partial<ChatSlot> = {}): void {
  const slot = {
    convId: 'conv-1',
    threadAgentId: null,
    agentStreamTools: null,
    projectId: null,
    isTemp: false,
    isInitialized: true,
    hasLoaded: true,
    messages: [],
    isStreaming: false,
    streamingContent: '',
    streamingQuestion: '',
    currentStatusMessage: null,
    streamingCitationMaps: null,
    streamingParts: [],
    userScrollOverride: false,
    savedScrollTop: null,
    savedScrollWasStreaming: false,
    activeExpandedMessageId: null,
    regenerateMessageId: null,
    streamingAssistantId: null,
    pendingCollections: [],
    artifacts: [],
    pendingAskUserQuestion: null,
    abortController: null,
    runId: null,
    stopping: false,
    remoteRunInProgress: false,
    messagePagination: null,
    lastAccessedAt: Date.now(),
    isOwner: true,
    ...overrides,
  } as ChatSlot;
  useChatStore.setState({ slots: { [SLOT_ID]: slot }, activeSlotId: SLOT_ID });
}

type Cb = {
  onParts?: (parts: unknown[]) => void;
  onAskUserQuestion?: (data: unknown) => void;
};

const firstParts = [{ type: 'text', text: 'Looking it up' }];
const trail = [
  { type: 'text', text: 'Looking it up' },
  { type: 'tool_call', toolCallId: 't1', toolName: 'search', args: {}, status: 'done' },
];
const question = {
  toolData: { name: 'ask_user_question', questions: [{ question: 'Which one?', options: [{ label: 'A' }] }] },
};

/**
 * First parts flush at the end of the task they arrive in (a due flush waits for the rest of that event's callbacks);
 * the next ones wait in the throttle timer when the question lands.
 */
async function askWhileTrailIsThrottled(cb: Cb): Promise<void> {
  cb.onParts?.(firstParts);
  await Promise.resolve();
  vi.advanceTimersByTime(1);
  cb.onParts?.(trail);
  expect(useChatStore.getState().slots[SLOT_ID]?.streamingParts, 'still throttled').toEqual(firstParts);
  cb.onAskUserQuestion?.(question);
}

beforeEach(() => {
  useChatStore.setState({ slots: {} });
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe('a question keeps the trail that was waiting to flush', () => {
  it('new message: the card opens with every trail part in the store', async () => {
    let cb: Cb = {};
    vi.spyOn(ChatApi, 'streamMessage').mockImplementation(((_req: unknown, c: Cb) => {
      cb = c;
      return new Promise(() => {});
    }) as never);
    seedSlot();
    void streamMessageForSlot(SLOT_ID, 'q', { query: 'q' } as never);
    await vi.waitFor(() => expect(cb.onParts).toBeDefined());

    await askWhileTrailIsThrottled(cb);

    const slot = useChatStore.getState().slots[SLOT_ID];
    expect(slot?.pendingAskUserQuestion?.status).toBe('pending');
    expect(slot?.streamingParts).toEqual(trail);
    await vi.advanceTimersByTimeAsync(1000);
    expect(useChatStore.getState().slots[SLOT_ID]?.streamingParts).toEqual(trail);
  });

  it('regenerate: the card opens with every trail part in the store', async () => {
    let cb: Cb = {};
    vi.spyOn(ChatApi, 'streamRegenerate').mockImplementation(((_c: string, _m: string, c: Cb) => {
      cb = c;
      return new Promise(() => {});
    }) as never);
    seedSlot({
      messages: [
        { role: 'user', id: 'u1', content: [{ type: 'text', text: 'q' }] },
        { role: 'assistant', id: 'b1', content: [{ type: 'text', text: 'old' }], metadata: { custom: { messageId: 'b1' } } },
      ],
    });
    void streamRegenerateForSlot(SLOT_ID, 'b1');
    await vi.waitFor(() => expect(cb.onParts).toBeDefined());

    await askWhileTrailIsThrottled(cb);

    const slot = useChatStore.getState().slots[SLOT_ID];
    expect(slot?.pendingAskUserQuestion?.status).toBe('pending');
    expect(slot?.streamingParts).toEqual(trail);
  });
});
