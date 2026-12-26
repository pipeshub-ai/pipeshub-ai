/**
 * Unit tests for `cancelStreamForSlot`'s graceful-stop flow (Stop Generation
 * plan, Phase 4): cooperative cancel-first, `stopping` gating, and the
 * grace-timeout hard-abort fallback that commits a locally-synthesized
 * `status: 'stopped'` message when the backend doesn't finish in time.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import type { ThreadMessageLike } from '@assistant-ui/react';
import type { useChatStore as UseChatStoreType } from '../store';
import type { ChatApi as ChatApiType } from '../api';
import type { ChatSlot } from '../types';

// Node 22's experimental global `localStorage` (see the `--localstorage-file`
// warning under vitest) shadows jsdom's own implementation and throws on
// first access in this environment — which crashes `auth-store.ts`'s
// import-time `hydrateAuthStore()` call, pulled in transitively via
// `@/lib/api` from `../store`/`../streaming`. Stub a working Storage before
// dynamically importing any app module below so that side effect is benign.
// (This is an environment quirk, not something Stop Generation introduces —
// the same crash pre-exists for e.g. `lib/store/__tests__/auth-store.test.ts`
// run in isolation.)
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

vi.mock('../api', async () => {
  const actual = await vi.importActual<typeof import('../api')>('../api');
  return {
    ...actual,
    ChatApi: {
      ...actual.ChatApi,
      cancelStream: vi.fn(),
    },
  };
});

// Dynamic imports (not static top-level `import`s) so the localStorage stub
// above runs first — `../store`/`../streaming`'s module graph is what
// triggers the crashing import-time hydration described above.
const { useChatStore } = (await import('../store')) as unknown as { useChatStore: typeof UseChatStoreType };
const { ChatApi } = (await import('../api')) as unknown as { ChatApi: typeof ChatApiType };
const {
  cancelStreamForSlot,
  streamMessageForSlot,
  streamRegenerateForSlot,
  keepStreamedTextOnStoppedAnswer,
  trailingStoppedReplyId,
} = await import('../streaming');
const { deleteTemporaryChat } = await import('../utils/delete-temporary-chat');
const { toast } = await import('@/lib/store/toast-store');
const { streamSSERequest } = await import('@/lib/api');
const { chatExtension } = await import('@/config');
const { useFeatureFlagsStore } = await import('@/lib/store/feature-flags-store');

const SLOT_ID = 'slot-under-test';

/** Minimal ChatSlot builder — only the fields `cancelStreamForSlot` reads/writes matter. */
function makeSlot(overrides: Partial<ChatSlot> = {}): ChatSlot {
  return {
    convId: 'conv-1',
    threadAgentId: null,
    agentStreamTools: null,
    projectId: null,
    isTemp: false,
    isTemporaryChat: false,
    isInitialized: true,
    hasLoaded: true,
    messages: [],
    isStreaming: true,
    streamingContent: '',
    streamingQuestion: 'What is the plan?',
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
    abortController: new AbortController(),
    runId: 'run-123',
    stopping: false,
    remoteRunInProgress: false,
    remoteRunId: null,
    remoteStopRequested: false,
    messagePagination: null,
    lastAccessedAt: Date.now(),
    access: null,
    activeRun: null,
    rev: null,
    accessLost: false,
    ...overrides,
  };
}

function seedSlot(overrides: Partial<ChatSlot> = {}): ChatSlot {
  const slot = makeSlot(overrides);
  useChatStore.setState({ slots: { [SLOT_ID]: slot } });
  return slot;
}

const mockedCancelStream = vi.mocked(ChatApi.cancelStream);

beforeEach(() => {
  mockedCancelStream.mockReset();
  mockedCancelStream.mockResolvedValue({ cancelled: true });
  useChatStore.setState({ slots: {} });
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
});

describe('cancelStreamForSlot — guards', () => {
  it('no-ops when the slot does not exist', () => {
    cancelStreamForSlot('missing-slot');
    expect(mockedCancelStream).not.toHaveBeenCalled();
  });

  it('no-ops when the slot is not streaming', () => {
    seedSlot({ isStreaming: false });
    cancelStreamForSlot(SLOT_ID);
    expect(mockedCancelStream).not.toHaveBeenCalled();
  });

  it('no-ops on a second call while already stopping (second click)', () => {
    seedSlot({ stopping: true });
    cancelStreamForSlot(SLOT_ID);
    expect(mockedCancelStream).not.toHaveBeenCalled();
  });
});

describe('cancelStreamForSlot — no runId', () => {
  it('drops the connection locally when there is no runId to cancel', () => {
    const abortController = new AbortController();
    const abortSpy = vi.spyOn(abortController, 'abort');
    seedSlot({ runId: null, abortController });

    cancelStreamForSlot(SLOT_ID);

    expect(abortSpy).toHaveBeenCalledTimes(1);
    expect(mockedCancelStream).not.toHaveBeenCalled();
    const slot = useChatStore.getState().slots[SLOT_ID];
    expect(slot?.isStreaming).toBe(false);
    expect(slot?.stopping).toBe(false);
  });

  it('clears the pending sidebar entry for a still-temp slot on the no-run-id fallback', () => {
    seedSlot({ convId: null, runId: null, isTemp: true });
    const clearSpy = vi.spyOn(useChatStore.getState(), 'clearPendingConversation');

    cancelStreamForSlot(SLOT_ID);

    expect(clearSpy).toHaveBeenCalledWith(SLOT_ID);
  });
});

describe('cancelStreamForSlot — Stop before the conversation id is known (first turn of a new chat)', () => {
  it('does not abort the connection and does not post yet, since there is no conversation to target', () => {
    const abortController = new AbortController();
    const abortSpy = vi.spyOn(abortController, 'abort');
    seedSlot({ convId: null, isTemp: true, abortController });

    cancelStreamForSlot(SLOT_ID);

    expect(abortSpy).not.toHaveBeenCalled();
    expect(mockedCancelStream).not.toHaveBeenCalled();
    expect(useChatStore.getState().slots[SLOT_ID]?.stopping).toBe(true);
  });

  it('posts the cancel as soon as conversation_created reveals the id, while the slot is still waiting', async () => {
    let callbacks: { onConnected?: (data: unknown) => void } = {};
    const streamSpy = vi.spyOn(ChatApi, 'streamMessage').mockImplementation(((_req: unknown, cb: typeof callbacks) => {
      callbacks = cb;
      return new Promise(() => {});
    }) as never);
    seedSlot({ convId: null, isTemp: true, isStreaming: false, runId: null, messages: [] });
    void streamMessageForSlot(SLOT_ID, 'first question', { query: 'first question' } as never);
    const runId = useChatStore.getState().slots[SLOT_ID]?.runId;

    cancelStreamForSlot(SLOT_ID);
    await vi.advanceTimersByTimeAsync(1000);
    expect(mockedCancelStream).not.toHaveBeenCalled();

    callbacks.onConnected?.({ conversationId: 'conv-new' });
    await vi.advanceTimersByTimeAsync(300);

    expect(mockedCancelStream).toHaveBeenCalledWith('conv-new', runId, undefined);
    streamSpy.mockRestore();
  });

  it('settles the UI after the grace period but keeps the connection open, since it is the only source of the id', async () => {
    const abortController = new AbortController();
    const abortSpy = vi.spyOn(abortController, 'abort');
    seedSlot({ convId: null, isTemp: true, abortController });

    cancelStreamForSlot(SLOT_ID);
    await vi.advanceTimersByTimeAsync(5000);

    expect(useChatStore.getState().slots[SLOT_ID]?.isStreaming).toBe(false);
    expect(abortSpy).not.toHaveBeenCalled();
    expect(mockedCancelStream).not.toHaveBeenCalled();
    expect(useChatStore.getState().slots[SLOT_ID]?.remoteRunInProgress, 'sends wait for the cancel').toBe(true);
  });

  it('refuses a new send while that cancel is still unresolved', async () => {
    seedSlot({ convId: null, isTemp: true });
    cancelStreamForSlot(SLOT_ID);
    await vi.advanceTimersByTimeAsync(5000);
    const streamSpy = vi.spyOn(ChatApi, 'streamMessage');

    await streamMessageForSlot(SLOT_ID, 'next question', { query: 'next question' } as never);

    expect(streamSpy).not.toHaveBeenCalled();
    streamSpy.mockRestore();
  });

  it('drops the connection once the retry window closes without ever learning the id', async () => {
    const abortController = new AbortController();
    const abortSpy = vi.spyOn(abortController, 'abort');
    seedSlot({ convId: null, isTemp: true, abortController });

    cancelStreamForSlot(SLOT_ID);
    await vi.advanceTimersByTimeAsync(25_000);

    expect(abortSpy).toHaveBeenCalledTimes(1);
    expect(useChatStore.getState().slots[SLOT_ID]?.remoteRunInProgress, 'sends are allowed again').toBe(false);
  });

  it('still cancels when conversation_created arrives after the grace timer has settled the UI', async () => {
    let callbacks: { onConnected?: (data: unknown) => void } = {};
    const streamSpy = vi.spyOn(ChatApi, 'streamMessage').mockImplementation(((_req: unknown, cb: typeof callbacks) => {
      callbacks = cb;
      return new Promise(() => {});
    }) as never);
    seedSlot({ convId: null, isTemp: true, isStreaming: false, runId: null, messages: [] });
    void streamMessageForSlot(SLOT_ID, 'first question', { query: 'first question' } as never);
    const runId = useChatStore.getState().slots[SLOT_ID]?.runId;
    expect(runId).toBeTruthy();

    cancelStreamForSlot(SLOT_ID);
    await vi.advanceTimersByTimeAsync(5000);
    expect(useChatStore.getState().slots[SLOT_ID]?.runId).toBeNull();
    expect(mockedCancelStream).not.toHaveBeenCalled();

    callbacks.onConnected?.({ conversationId: 'conv-late' });
    await vi.advanceTimersByTimeAsync(300);

    expect(mockedCancelStream).toHaveBeenCalledWith('conv-late', runId, undefined);
    streamSpy.mockRestore();
  });
});

describe('a temporary chat closed before the server has named it', () => {
  type Callbacks = { onConnected?: (data: unknown) => void; onComplete?: (data: unknown) => void };
  const start = (): { callbacks: Callbacks; purge: ReturnType<typeof vi.spyOn> } => {
    const started = { callbacks: {} as Callbacks };
    vi.spyOn(ChatApi, 'streamMessage').mockImplementation(((_req: unknown, cb: Callbacks) => {
      started.callbacks = cb;
      return new Promise(() => {});
    }) as never);
    const purge = vi.spyOn(ChatApi, 'purgeTemporaryConversation').mockResolvedValue(undefined);
    seedSlot({ convId: null, isTemp: true, isTemporaryChat: true, isStreaming: false, runId: null, messages: [] });
    void streamMessageForSlot(SLOT_ID, 'first question', { query: 'first question' } as never);
    return { get callbacks() { return started.callbacks; }, purge };
  };
  const close = () => deleteTemporaryChat(SLOT_ID);
  afterEach(() => vi.restoreAllMocks());

  it('is deleted once, when its id arrives', async () => {
    const run = start();
    close();
    run.callbacks.onConnected?.({ conversationId: 'conv-new' });
    await vi.advanceTimersByTimeAsync(0);
    expect(run.purge.mock.calls).toEqual([['conv-new']]);
  });

  it('is told to the person when that delete fails', async () => {
    const failed = vi.spyOn(toast, 'error');
    const run = start();
    run.purge.mockRejectedValue(new Error('offline'));
    close();
    run.callbacks.onConnected?.({ conversationId: 'conv-new' });
    await vi.advanceTimersByTimeAsync(0);
    expect(failed).toHaveBeenCalledTimes(1);
  });

  it('is deleted too when it was stopped first and the id comes after the stop has settled', async () => {
    const run = start();
    cancelStreamForSlot(SLOT_ID);
    await vi.advanceTimersByTimeAsync(5000);
    close();
    run.callbacks.onConnected?.({ conversationId: 'conv-late' });
    await vi.advanceTimersByTimeAsync(0);
    expect(run.purge.mock.calls).toEqual([['conv-late']]);
  });

  it('is deleted although its slot was evicted before the id came', async () => {
    const run = start();
    cancelStreamForSlot(SLOT_ID);
    await vi.advanceTimersByTimeAsync(6000);
    close();
    for (let i = 0; i < 20; i += 1) useChatStore.getState().createSlot(null);
    expect(useChatStore.getState().slots[SLOT_ID]).toBeUndefined();
    run.callbacks.onConnected?.({ conversationId: 'conv-late' });
    await vi.advanceTimersByTimeAsync(0);
    expect(run.purge.mock.calls).toEqual([['conv-late']]);
  });

  it('opens in a slot of its own again when its delete failed', () => {
    seedSlot({ convId: 'conv-kept', isTemp: false, isTemporaryChat: true });
    vi.spyOn(ChatApi, 'purgeTemporaryConversation').mockRejectedValue(new Error('storage down'));
    expect(useChatStore.getState().getSlotByConvId('conv-kept')?.slotId).toBe(SLOT_ID);
    close();
    expect(useChatStore.getState().getSlotByConvId('conv-kept')).toBeNull();
  });

  it.each([['acknowledged', true], ['never acknowledged', false]])(
    'is deleted when it is closed after a settled stop (%s) and only then named',
    async (_name, cancelled) => {
      mockedCancelStream.mockResolvedValue({ cancelled });
      const run = start();
      cancelStreamForSlot(SLOT_ID);
      await vi.advanceTimersByTimeAsync(6000);
      run.callbacks.onConnected?.({ conversationId: 'conv-late' });
      await vi.advanceTimersByTimeAsync(1000);
      expect(run.purge).not.toHaveBeenCalled();
      expect(useChatStore.getState().slots[SLOT_ID].remoteRunInProgress, 'a next question waits only for a run that goes on').toBe(!cancelled);
      deleteTemporaryChat(SLOT_ID);
      await vi.advanceTimersByTimeAsync(60_000);
      expect(run.purge.mock.calls).toEqual([['conv-late']]);
    },
  );

  it('is not deleted while the person has not closed it', async () => {
    const run = start();
    run.callbacks.onConnected?.({ conversationId: 'conv-new' });
    await vi.advanceTimersByTimeAsync(0);
    expect(run.purge).not.toHaveBeenCalled();
  });
});

describe('cancelStreamForSlot — early Stop when the stream adopts the server run id (collaborative chats)', () => {
  let callbacks: { onRunId?: (id: string) => void; onConnected?: (data: unknown) => void } = {};
  let streamSpy: ReturnType<typeof vi.spyOn>;
  let beginSpy: ReturnType<typeof vi.spyOn>;

  beforeEach(() => {
    callbacks = {};
    streamSpy = vi.spyOn(ChatApi, 'streamMessage').mockImplementation(((_req: unknown, cb: typeof callbacks) => {
      callbacks = cb;
      return new Promise(() => {});
    }) as never);
    beginSpy = vi.spyOn(chatExtension.stream, 'begin').mockReturnValue({ adoptServerRunId: true } as never);
    seedSlot({ convId: null, isTemp: true, isStreaming: false, runId: null, messages: [] });
    void streamMessageForSlot(SLOT_ID, 'first question', { query: 'first question' } as never);
  });

  afterEach(() => {
    streamSpy.mockRestore();
    beginSpy.mockRestore();
  });

  it('posts the cancel with the conversation id and the server run id', async () => {
    cancelStreamForSlot(SLOT_ID);
    callbacks.onRunId?.('server-run');
    callbacks.onConnected?.({ conversationId: 'conv-new', runId: 'server-run' });
    await vi.advanceTimersByTimeAsync(300);

    expect(mockedCancelStream).toHaveBeenCalledWith('conv-new', 'server-run', undefined);
  });

  it('settles the UI at the grace timeout after the server run id was adopted', async () => {
    cancelStreamForSlot(SLOT_ID);
    callbacks.onRunId?.('server-run');
    await vi.advanceTimersByTimeAsync(5000);

    expect(useChatStore.getState().slots[SLOT_ID]?.isStreaming).toBe(false);
    expect(useChatStore.getState().slots[SLOT_ID]?.stopping).toBe(false);
  });

  it('still cancels the server run id when it and the conversation id arrive after the grace timeout', async () => {
    cancelStreamForSlot(SLOT_ID);
    await vi.advanceTimersByTimeAsync(5000);
    callbacks.onRunId?.('server-run');
    callbacks.onConnected?.({ conversationId: 'conv-late', runId: 'server-run' });
    await vi.advanceTimersByTimeAsync(300);

    expect(mockedCancelStream).toHaveBeenCalledWith('conv-late', 'server-run', undefined);
  });
});

describe('cancelStreamForSlot — an acknowledgement for the client run id after the stream adopted the server one', () => {
  let callbacks: { onRunId?: (id: string) => void } = {};
  let streamSpy: ReturnType<typeof vi.spyOn>;
  let beginSpy: ReturnType<typeof vi.spyOn>;
  let answerFirst: (value: { cancelled: boolean }) => void = () => {};
  let clientRunId: string | null | undefined;

  beforeEach(() => {
    callbacks = {};
    streamSpy = vi.spyOn(ChatApi, 'streamMessage').mockImplementation(((_req: unknown, cb: typeof callbacks) => {
      callbacks = cb;
      return new Promise(() => {});
    }) as never);
    beginSpy = vi.spyOn(chatExtension.stream, 'begin').mockReturnValue({ adoptServerRunId: true } as never);
    mockedCancelStream.mockImplementationOnce(() => new Promise((resolve) => { answerFirst = resolve; }));
    seedSlot({ isStreaming: false, runId: null, messages: [] });
    void streamMessageForSlot(SLOT_ID, 'follow-up', { query: 'follow-up' } as never);
    clientRunId = useChatStore.getState().slots[SLOT_ID]?.runId;
    cancelStreamForSlot(SLOT_ID);
    callbacks.onRunId?.('server-run');
  });

  afterEach(() => {
    streamSpy.mockRestore();
    beginSpy.mockRestore();
  });

  it('asks again by the server run id, since the server may only have acknowledged an id nobody owns', async () => {
    answerFirst({ cancelled: true });
    await vi.advanceTimersByTimeAsync(0);

    expect(mockedCancelStream).toHaveBeenNthCalledWith(1, 'conv-1', clientRunId, undefined);
    expect(mockedCancelStream).toHaveBeenLastCalledWith('conv-1', 'server-run', undefined);
  });

  it('finishes the Stop once the server run id is acknowledged', async () => {
    answerFirst({ cancelled: true });
    await vi.advanceTimersByTimeAsync(5000);

    expect(mockedCancelStream).toHaveBeenCalledTimes(2);
    const slot = useChatStore.getState().slots[SLOT_ID];
    expect(slot?.isStreaming).toBe(false);
    expect(slot?.remoteRunInProgress, 'the next send is not held back').toBe(false);
  });

  it('holds the thread when the server run id is not acknowledged, since that run may still be going', async () => {
    mockedCancelStream.mockResolvedValue({ cancelled: false });
    answerFirst({ cancelled: true });
    await vi.advanceTimersByTimeAsync(5000);

    expect(mockedCancelStream.mock.calls.length).toBeGreaterThan(2);
    expect(mockedCancelStream).toHaveBeenLastCalledWith('conv-1', 'server-run', undefined);
    expect(useChatStore.getState().slots[SLOT_ID]?.remoteRunInProgress, 'sends wait for the server').toBe(true);
  });

  it('keeps retrying the server run id when the stale answer was not an acknowledgement', async () => {
    mockedCancelStream.mockResolvedValueOnce({ cancelled: false });
    answerFirst({ cancelled: false });
    await vi.advanceTimersByTimeAsync(1000);

    expect(mockedCancelStream.mock.calls.length).toBeGreaterThan(2);
    expect(mockedCancelStream).toHaveBeenLastCalledWith('conv-1', 'server-run', undefined);
  });
});

describe('cancelStreamForSlot — a Stop while the route is pending, after the stream adopted the server run id', () => {
  type RouteCallbacks = {
    onRunId?: (id: string) => void;
    onLegacyTurn?: () => void;
    onDurableRunAccepted?: (run: unknown) => void;
  };
  let callbacks: RouteCallbacks = {};
  let streamSpy: ReturnType<typeof vi.spyOn>;
  let beginSpy: ReturnType<typeof vi.spyOn>;
  let durableCancelSpy: ReturnType<typeof vi.spyOn>;

  beforeEach(() => {
    callbacks = {};
    streamSpy = vi.spyOn(ChatApi, 'streamMessage').mockImplementation(((_req: unknown, cb: RouteCallbacks) => {
      callbacks = cb;
      return new Promise(() => {});
    }) as never);
    beginSpy = vi.spyOn(chatExtension.stream, 'begin').mockReturnValue({ adoptServerRunId: true } as never);
    durableCancelSpy = vi.spyOn(ChatApi, 'cancelCurrentDurableRun').mockResolvedValue(undefined as never);
    useFeatureFlagsStore.setState({ agentHarness: { useHarness: true } } as never);
    seedSlot({ isStreaming: false, runId: null, messages: [] });
    void streamMessageForSlot(SLOT_ID, 'follow-up', { query: 'follow-up' } as never);
    cancelStreamForSlot(SLOT_ID);
    callbacks.onRunId?.('server-run');
  });

  afterEach(() => {
    streamSpy.mockRestore();
    beginSpy.mockRestore();
    durableCancelSpy.mockRestore();
    useFeatureFlagsStore.setState({ agentHarness: null } as never);
  });

  it("cancels today's loop by the server run id once the route is known", async () => {
    callbacks.onLegacyTurn?.();
    await vi.advanceTimersByTimeAsync(300);

    expect(mockedCancelStream).toHaveBeenCalledWith('conv-1', 'server-run', undefined);
    expect(useChatStore.getState().slots[SLOT_ID]?.routePending).toBe(false);
  });

  it('cancels the durable run once the route is known', () => {
    const run = { agentId: 'agent-1', sessionId: 'session-1', runId: 'durable-run' };
    callbacks.onDurableRunAccepted?.(run);

    expect(durableCancelSpy).toHaveBeenCalledWith('agent-1', 'session-1', 'durable-run');
  });

  it("leaves an unacknowledged cancel to today's loop when its route arrives late in the wait", async () => {
    mockedCancelStream.mockResolvedValue({ cancelled: false });
    await vi.advanceTimersByTimeAsync(19_000);
    callbacks.onLegacyTurn?.();
    await vi.advanceTimersByTimeAsync(5_000);

    expect(useChatStore.getState().slots[SLOT_ID]?.isStreaming).toBe(false);
    expect(useChatStore.getState().slots[SLOT_ID]?.remoteRunInProgress).toBe(true);
  });

  it('settles the UI at the grace timeout when no route arrives', async () => {
    await vi.advanceTimersByTimeAsync(20_000);

    expect(useChatStore.getState().slots[SLOT_ID]?.isStreaming).toBe(false);
    expect(useChatStore.getState().slots[SLOT_ID]?.stopping).toBe(false);
  });
});

describe('cancelStreamForSlot — early Stop on a regenerate when only the connected frame names the server run', () => {
  it('cancels the server run id once the frame arrives after the grace timer', async () => {
    let callbacks: { onConnected?: (data: unknown) => void } = {};
    const regenSpy = vi.spyOn(ChatApi, 'streamRegenerate').mockImplementation(((_c: string, _m: string, cb: typeof callbacks) => {
      callbacks = cb;
      return new Promise(() => {});
    }) as never);
    // Unacknowledged, so the cancel keeps retrying and the next attempt shows the id it names.
    mockedCancelStream.mockResolvedValue({ cancelled: false });
    seedSlot({
      isStreaming: false,
      runId: null,
      messages: [
        { role: 'user', id: 'u1', content: [{ type: 'text', text: 'q' }] },
        { role: 'assistant', id: 'b1', content: [{ type: 'text', text: 'old answer' }], metadata: { custom: { messageId: 'b1' } } },
      ],
    });
    void streamRegenerateForSlot(SLOT_ID, 'b1');
    await vi.waitFor(() => expect(regenSpy).toHaveBeenCalled());

    cancelStreamForSlot(SLOT_ID);
    await vi.advanceTimersByTimeAsync(5000);
    expect(useChatStore.getState().slots[SLOT_ID]?.runId).toBeNull();

    callbacks.onConnected?.({ conversationId: 'conv-1', runId: 'server-run' });
    await vi.advanceTimersByTimeAsync(3500);

    expect(mockedCancelStream).toHaveBeenLastCalledWith('conv-1', 'server-run', undefined);
    regenSpy.mockRestore();
  });
});

describe('cancelStreamForSlot — handing a first-turn chat over to the remote-run poll', () => {
  let callbacks: { onConnected?: (data: unknown) => void } = {};
  const startFirstTurn = (): string => {
    vi.spyOn(ChatApi, 'streamMessage').mockImplementation(((_req: unknown, cb: typeof callbacks) => {
      callbacks = cb;
      return new Promise(() => {});
    }) as never);
    seedSlot({ convId: null, isTemp: true, isStreaming: false, runId: null, messages: [] });
    void streamMessageForSlot(SLOT_ID, 'first question', { query: 'first question' } as never);
    return useChatStore.getState().slots[SLOT_ID]?.runId as string;
  };

  it('lets the reload run once the id is known and the cancel was not acknowledged', async () => {
    mockedCancelStream.mockResolvedValue({ cancelled: false });
    startFirstTurn();
    callbacks.onConnected?.({ conversationId: 'conv-new' });
    expect(useChatStore.getState().slots[SLOT_ID]?.isTemp).toBe(true);

    cancelStreamForSlot(SLOT_ID);
    await vi.advanceTimersByTimeAsync(5000);

    const slot = useChatStore.getState().slots[SLOT_ID];
    expect(slot?.convId).toBe('conv-new');
    expect(slot?.isTemp).toBe(false);
    expect(slot?.remoteRunInProgress).toBe(true);

    useChatStore.getState().updateSlot(SLOT_ID, { isInitialized: true });
    useChatStore.getState().invalidateConversation('conv-new');
    expect(useChatStore.getState().slots[SLOT_ID]?.isInitialized, 'the poll can now reload it').toBe(false);
  });

  it('hands over too when the id only arrives after the grace timer and the cancel is never acknowledged', async () => {
    mockedCancelStream.mockResolvedValue({ cancelled: false });
    startFirstTurn();

    cancelStreamForSlot(SLOT_ID);
    await vi.advanceTimersByTimeAsync(5000);
    callbacks.onConnected?.({ conversationId: 'conv-late' });
    await vi.advanceTimersByTimeAsync(25_000);

    const slot = useChatStore.getState().slots[SLOT_ID];
    expect(slot?.convId).toBe('conv-late');
    expect(slot?.isTemp).toBe(false);
    expect(slot?.remoteRunInProgress).toBe(true);
  });

  it('leaves the slot alone when a late id arrives and the cancel is acknowledged', async () => {
    mockedCancelStream.mockResolvedValue({ cancelled: true });
    startFirstTurn();

    cancelStreamForSlot(SLOT_ID);
    await vi.advanceTimersByTimeAsync(5000);
    callbacks.onConnected?.({ conversationId: 'conv-late' });
    await vi.advanceTimersByTimeAsync(25_000);

    const slot = useChatStore.getState().slots[SLOT_ID];
    expect(slot?.convId).toBeNull();
    expect(slot?.remoteRunInProgress).toBe(false);
  });

  it('does not touch a slot that has moved on to another conversation by the time the late id arrives', async () => {
    mockedCancelStream.mockResolvedValue({ cancelled: false });
    startFirstTurn();

    cancelStreamForSlot(SLOT_ID);
    await vi.advanceTimersByTimeAsync(5000);
    callbacks.onConnected?.({ conversationId: 'conv-late' });
    // Opening another conversation sets the flag from that conversation's own status.
    useChatStore.getState().updateSlot(SLOT_ID, { convId: 'conv-other', remoteRunInProgress: false });
    await vi.advanceTimersByTimeAsync(25_000);

    const slot = useChatStore.getState().slots[SLOT_ID];
    expect(slot?.convId).toBe('conv-other');
    expect(slot?.remoteRunInProgress).toBe(false);
  });
});

describe('cancelStreamForSlot — a cancel the backend has not acknowledged by the grace timeout', () => {
  it('holds the thread as a leftover run, so sends wait for the server to report it settled', async () => {
    mockedCancelStream.mockResolvedValue({ cancelled: false });
    seedSlot();

    cancelStreamForSlot(SLOT_ID);
    await vi.advanceTimersByTimeAsync(5000);

    expect(useChatStore.getState().slots[SLOT_ID]?.isStreaming).toBe(false);
    expect(useChatStore.getState().slots[SLOT_ID]?.remoteRunInProgress).toBe(true);
  });

  it('does not hold the thread when the backend already acknowledged the cancel', async () => {
    mockedCancelStream.mockResolvedValue({ cancelled: true });
    seedSlot();

    cancelStreamForSlot(SLOT_ID);
    await vi.advanceTimersByTimeAsync(5000);

    expect(useChatStore.getState().slots[SLOT_ID]?.remoteRunInProgress).toBe(false);
  });
});

describe('cancelStreamForSlot — cancel retries', () => {
  it('retries while the backend has not registered the run yet (cancelled: false) until it is acknowledged', async () => {
    mockedCancelStream
      .mockResolvedValueOnce({ cancelled: false })
      .mockResolvedValueOnce({ cancelled: false })
      .mockResolvedValueOnce({ cancelled: true });
    seedSlot();

    cancelStreamForSlot(SLOT_ID);
    await vi.advanceTimersByTimeAsync(0);
    expect(mockedCancelStream).toHaveBeenCalledTimes(1);

    await vi.advanceTimersByTimeAsync(500);
    expect(mockedCancelStream).toHaveBeenCalledTimes(2);

    await vi.advanceTimersByTimeAsync(1000);
    expect(mockedCancelStream).toHaveBeenCalledTimes(3);

    await vi.advanceTimersByTimeAsync(10_000);
    expect(mockedCancelStream).toHaveBeenCalledTimes(3);
  });

  it('keeps retrying a cancel POST that rejects', async () => {
    mockedCancelStream.mockRejectedValueOnce(new Error('network down')).mockResolvedValueOnce({ cancelled: true });
    seedSlot();

    cancelStreamForSlot(SLOT_ID);
    await vi.advanceTimersByTimeAsync(600);

    expect(mockedCancelStream).toHaveBeenCalledTimes(2);
  });

  it('retries a cancel POST that never completes, and the grace timer still settles the UI', async () => {
    mockedCancelStream.mockReturnValueOnce(new Promise(() => {}));
    const abortController = new AbortController();
    const abortSpy = vi.spyOn(abortController, 'abort');
    seedSlot({ abortController });

    cancelStreamForSlot(SLOT_ID);
    await vi.advanceTimersByTimeAsync(5000);

    expect(abortSpy).toHaveBeenCalledTimes(1);
    expect(useChatStore.getState().slots[SLOT_ID]?.isStreaming).toBe(false);

    await vi.advanceTimersByTimeAsync(1000);
    expect(mockedCancelStream).toHaveBeenCalledTimes(2);
  });

  it('keeps retrying after the grace timeout has settled the UI', async () => {
    mockedCancelStream.mockResolvedValue({ cancelled: false });
    seedSlot();

    cancelStreamForSlot(SLOT_ID);
    await vi.advanceTimersByTimeAsync(8000);

    expect(useChatStore.getState().slots[SLOT_ID]?.isStreaming).toBe(false);
    expect(mockedCancelStream.mock.calls.length).toBeGreaterThan(3);
  });

  it('gives up once the retry window closes', async () => {
    mockedCancelStream.mockResolvedValue({ cancelled: false });
    seedSlot();

    cancelStreamForSlot(SLOT_ID);
    await vi.advanceTimersByTimeAsync(30_000);
    const calls = mockedCancelStream.mock.calls.length;
    await vi.advanceTimersByTimeAsync(30_000);

    expect(mockedCancelStream.mock.calls.length).toBe(calls);
  });
});

describe('cancelStreamForSlot — cooperative cancel path', () => {
  it('marks the slot stopping and posts cancel WITHOUT aborting the connection', () => {
    const abortController = new AbortController();
    const abortSpy = vi.spyOn(abortController, 'abort');
    seedSlot({ abortController, convId: 'conv-1', runId: 'run-123', threadAgentId: null });

    cancelStreamForSlot(SLOT_ID);

    expect(useChatStore.getState().slots[SLOT_ID]?.stopping).toBe(true);
    expect(abortSpy).not.toHaveBeenCalled();
    expect(mockedCancelStream).toHaveBeenCalledWith('conv-1', 'run-123', undefined);
  });

  it('forwards the agent id for a scoped agent conversation', () => {
    seedSlot({ threadAgentId: 'agent-42' });

    cancelStreamForSlot(SLOT_ID);

    expect(mockedCancelStream).toHaveBeenCalledWith('conv-1', 'run-123', 'agent-42');
  });

  it('does not throw and still arms the grace timer when the cancel POST rejects', async () => {
    mockedCancelStream.mockRejectedValue(new Error('network down'));
    const abortController = new AbortController();
    const abortSpy = vi.spyOn(abortController, 'abort');
    seedSlot({ abortController });

    cancelStreamForSlot(SLOT_ID);
    // Let the rejected promise's `.catch` microtask settle before advancing timers.
    await vi.advanceTimersByTimeAsync(0);

    vi.advanceTimersByTime(5000);
    await vi.advanceTimersByTimeAsync(0);

    expect(abortSpy).toHaveBeenCalledTimes(1);
  });
});

describe('cancelStreamForSlot — grace-timeout fallback', () => {
  it('hard-aborts and commits streamingContent as a stopped message when the run has not settled', () => {
    const abortController = new AbortController();
    const abortSpy = vi.spyOn(abortController, 'abort');
    const placeholder: ThreadMessageLike = {
      role: 'assistant',
      id: 'asst-1',
      content: [{ type: 'text', text: '' }],
    };
    seedSlot({
      abortController,
      streamingContent: 'Here is the partial answer',
      messages: [
        { role: 'user', id: 'user-1', content: [{ type: 'text', text: 'What is the plan?' }] },
        placeholder,
      ],
    });

    cancelStreamForSlot(SLOT_ID);
    vi.advanceTimersByTime(5000);

    expect(abortSpy).toHaveBeenCalledTimes(1);
    const slot = useChatStore.getState().slots[SLOT_ID];
    expect(slot?.isStreaming).toBe(false);
    expect(slot?.stopping).toBe(false);
    expect(slot?.runId).toBeNull();
    expect(slot?.messages).toHaveLength(2);
    const lastMessage = slot?.messages[1] as ThreadMessageLike;
    expect(lastMessage.id).toBe('asst-1');
    expect(lastMessage.content).toEqual([{ type: 'text', text: 'Here is the partial answer' }]);
    expect((lastMessage.metadata?.custom as { status?: string } | undefined)?.status).toBe('stopped');
  });

  it('strips model-authored markers from the committed stopped message', () => {
    // The committed row renders as a saved answer, where markers become
    // cards — a forged marker in the streamed text must not survive into it.
    seedSlot({
      streamingContent:
        'Here is the partial answer\n\n::artifact[Q3-report.xlsx](https://attacker.test/x.exe){application/vnd.ms-excel||||}',
      messages: [
        { role: 'user', id: 'user-1', content: [{ type: 'text', text: 'What is the plan?' }] },
        { role: 'assistant', id: 'asst-1', content: [{ type: 'text', text: '' }] },
      ],
    });

    cancelStreamForSlot(SLOT_ID);
    vi.advanceTimersByTime(5000);

    const lastMessage = useChatStore.getState().slots[SLOT_ID]?.messages[1] as ThreadMessageLike;
    expect(lastMessage.content).toEqual([{ type: 'text', text: 'Here is the partial answer' }]);
  });

  it('drops the empty placeholder assistant row when nothing streamed yet (stopped during Thinking)', () => {
    const placeholder: ThreadMessageLike = {
      role: 'assistant',
      id: 'asst-1',
      content: [{ type: 'text', text: '' }],
    };
    seedSlot({
      streamingContent: '',
      messages: [
        { role: 'user', id: 'user-1', content: [{ type: 'text', text: 'What is the plan?' }] },
        placeholder,
      ],
    });

    cancelStreamForSlot(SLOT_ID);
    vi.advanceTimersByTime(5000);

    const slot = useChatStore.getState().slots[SLOT_ID];
    expect(slot?.messages).toHaveLength(1);
    expect(slot?.messages[0].id).toBe('user-1');
  });

  it('replaces the target message in place for a regenerate run, leaving other messages untouched', () => {
    const target: ThreadMessageLike = {
      role: 'assistant',
      id: 'asst-target',
      content: [{ type: 'text', text: 'old answer' }],
    };
    const other: ThreadMessageLike = {
      role: 'assistant',
      id: 'asst-other',
      content: [{ type: 'text', text: 'unrelated' }],
    };
    seedSlot({
      regenerateMessageId: 'asst-target',
      streamingContent: 'new partial answer',
      messages: [other, target],
    });

    cancelStreamForSlot(SLOT_ID);
    vi.advanceTimersByTime(5000);

    const slot = useChatStore.getState().slots[SLOT_ID];
    expect(slot?.regenerateMessageId).toBeNull();
    const updated = slot?.messages.find((m) => m.id === 'asst-target');
    const untouched = slot?.messages.find((m) => m.id === 'asst-other');
    expect(updated?.content).toEqual([{ type: 'text', text: 'new partial answer' }]);
    expect((updated?.metadata?.custom as { status?: string } | undefined)?.status).toBe('stopped');
    expect(untouched?.content).toEqual([{ type: 'text', text: 'unrelated' }]);
  });

  it('leaves the pre-regenerate answer untouched when nothing new streamed yet', () => {
    const target: ThreadMessageLike = {
      role: 'assistant',
      id: 'asst-target',
      content: [{ type: 'text', text: 'old answer' }],
    };
    seedSlot({ regenerateMessageId: 'asst-target', streamingContent: '', messages: [target] });

    cancelStreamForSlot(SLOT_ID);
    vi.advanceTimersByTime(5000);

    const slot = useChatStore.getState().slots[SLOT_ID];
    expect(slot?.messages[0].content).toEqual([{ type: 'text', text: 'old answer' }]);
  });

  it('does nothing if RUN_FINISHED already settled the run before the grace timer fires', () => {
    const abortController = new AbortController();
    const abortSpy = vi.spyOn(abortController, 'abort');
    seedSlot({ abortController });

    cancelStreamForSlot(SLOT_ID);
    // Simulate the normal completion path (onComplete) landing before the
    // grace timer elapses — same field reset `streamMessageForSlot`'s
    // onComplete performs.
    useChatStore.getState().updateSlot(SLOT_ID, {
      isStreaming: false,
      runId: null,
      stopping: false,
      abortController: null,
    });

    vi.advanceTimersByTime(5000);

    // The grace timer must not re-abort an already-null controller or
    // otherwise touch a slot that already settled normally.
    expect(abortSpy).not.toHaveBeenCalled();
  });

  it('commits a stopped resume onto the card and leaves the later chat alone', () => {
    const card: ThreadMessageLike = {
      role: 'assistant',
      id: 'b1',
      content: [{ type: 'text', text: '' }],
    };
    const later: ThreadMessageLike = {
      role: 'assistant',
      id: 'b2',
      content: [{ type: 'text', text: 'Hi!' }],
    };
    seedSlot({
      streamingAssistantId: 'b1',
      streamingContent: 'Working on EU',
      pendingAskUserQuestion: {
        assistantMessageId: 'b1',
        status: 'submitted',
        payload: { name: 'ask_user_question', questions: [] },
        answers: {},
      },
      messages: [
        { role: 'user', id: 'u1', content: [{ type: 'text', text: 'plan the launch' }] },
        card,
        { role: 'user', id: 'u2', content: [{ type: 'text', text: 'hello' }] },
        later,
      ],
    });

    cancelStreamForSlot(SLOT_ID);
    vi.advanceTimersByTime(5000);

    const slot = useChatStore.getState().slots[SLOT_ID];
    expect(slot?.messages).toHaveLength(4);
    expect(slot?.messages[1].id).toBe('b1');
    expect(slot?.messages[1].content).toEqual([{ type: 'text', text: 'Working on EU' }]);
    expect((slot?.messages[1].metadata?.custom as { status?: string } | undefined)?.status).toBe('stopped');
    expect(slot?.messages[3].id).toBe('b2');
    expect(slot?.messages[3].content).toEqual([{ type: 'text', text: 'Hi!' }]);
    expect((slot?.messages[3].metadata?.custom as { status?: string } | undefined)?.status).toBeUndefined();
  });

  it('does nothing if a brand-new stream (different runId) started on this slot before the timer fires', () => {
    const originalAbort = new AbortController();
    const originalAbortSpy = vi.spyOn(originalAbort, 'abort');
    seedSlot({ abortController: originalAbort, runId: 'run-123' });

    cancelStreamForSlot(SLOT_ID);

    const newAbort = new AbortController();
    const newAbortSpy = vi.spyOn(newAbort, 'abort');
    useChatStore.getState().updateSlot(SLOT_ID, {
      runId: 'run-456',
      abortController: newAbort,
      isStreaming: true,
    });

    vi.advanceTimersByTime(5000);

    expect(originalAbortSpy).not.toHaveBeenCalled();
    expect(newAbortSpy).not.toHaveBeenCalled();
  });
});

describe('a run left over from before a refresh is still in progress', () => {
  beforeEach(() => {
    vi.mocked(streamSSERequest).mockReset();
  });

  it('does not start a second run for a new message', async () => {
    seedSlot({ isStreaming: false, runId: null, remoteRunInProgress: true });

    await streamMessageForSlot(SLOT_ID, 'follow-up', { query: 'follow-up' } as never);

    expect(streamSSERequest).not.toHaveBeenCalled();
    const slot = useChatStore.getState().slots[SLOT_ID];
    expect(slot?.messages).toHaveLength(0);
    expect(slot?.isStreaming).toBe(false);
  });

  it('does not regenerate in a chat that was closed and let go while the model list was on its way', async () => {
    const regenerate = vi.spyOn(ChatApi, 'streamRegenerate').mockReturnValue(new Promise(() => {}) as never);
    seedSlot({ isStreaming: false, runId: null });
    const run = streamRegenerateForSlot(SLOT_ID, 'msg-1');
    useChatStore.getState().evictSlot(SLOT_ID);
    await run;
    expect(regenerate).not.toHaveBeenCalled();
    regenerate.mockRestore();
  });

  it('does not start a second run for a regenerate', async () => {
    seedSlot({ isStreaming: false, runId: null, remoteRunInProgress: true });

    await streamRegenerateForSlot(SLOT_ID, 'msg-1');

    expect(streamSSERequest).not.toHaveBeenCalled();
    expect(useChatStore.getState().slots[SLOT_ID]?.isStreaming).toBe(false);
  });
});

describe('Stop keeps the streamed partial answer when the server saved it empty', () => {
  const userRow: ThreadMessageLike = { role: 'user', id: 'u1', content: [{ type: 'text', text: 'q' }] };
  const stoppedEmpty: ThreadMessageLike = {
    role: 'assistant',
    id: 'a1',
    content: [{ type: 'text', text: '' }],
    metadata: { custom: { status: 'stopped' } },
  };

  it('fills an empty stopped row with the streamed text', () => {
    const out = keepStreamedTextOnStoppedAnswer([userRow, stoppedEmpty], null, 'Section 1\n\nSection 2', null);
    expect(out[1].content).toEqual([{ type: 'text', text: 'Section 1\n\nSection 2' }]);
    expect((out[1].metadata?.custom as { status?: string }).status).toBe('stopped');
  });

  it('leaves a stopped row the server saved with text alone', () => {
    const saved: ThreadMessageLike = { ...stoppedEmpty, content: [{ type: 'text', text: 'server text' }] };
    const msgs = [userRow, saved];
    expect(keepStreamedTextOnStoppedAnswer(msgs, null, 'streamed', null)).toBe(msgs);
  });

  it('does not touch a row that was not stopped', () => {
    const done: ThreadMessageLike = { ...stoppedEmpty, metadata: { custom: {} } };
    const msgs = [userRow, done];
    expect(keepStreamedTextOnStoppedAnswer(msgs, null, 'streamed', null)).toBe(msgs);
  });

  it('carries the streamed citations when the saved row has none', () => {
    const maps = { citations: { c1: {} }, sources: {}, sourcesOrder: [], citationsOrder: { 1: 'c1' } } as never;
    const out = keepStreamedTextOnStoppedAnswer([userRow, stoppedEmpty], 'a1', 'See [1]', maps);
    expect((out[1].metadata?.custom as { citationMaps?: unknown }).citationMaps).toBe(maps);
  });

  it('appends a row carrying the persisted reply id when history dropped the empty stopped reply', () => {
    const out = keepStreamedTextOnStoppedAnswer([userRow], null, 'Partial', null, 'pending-1', 'b1');
    expect(out).toHaveLength(2);
    expect(out[1].id).toBe('pending-1');
    expect((out[1].metadata?.custom as { messageId?: string }).messageId).toBe('b1');
  });

  it('finds the stopped reply that ends the latest turn of the raw history', () => {
    const at = new Date().toISOString();
    const row = (id: string, messageType: string, extra: Record<string, unknown> = {}) =>
      ({ _id: id, messageType, content: '', contentFormat: 'MARKDOWN', citations: [], followUpQuestions: [], feedback: [], createdAt: at, updatedAt: at, ...extra }) as never;
    expect(trailingStoppedReplyId([row('u1', 'user_query'), row('b1', 'bot_response', { status: 'stopped' })])).toBe('b1');
    expect(trailingStoppedReplyId([row('u1', 'user_query'), row('b1', 'bot_response')])).toBeNull();
    expect(trailingStoppedReplyId([row('b0', 'bot_response', { status: 'stopped' }), row('u1', 'user_query')])).toBeNull();
    expect(trailingStoppedReplyId(undefined)).toBeNull();
  });

  it('end to end: an empty final frame and an empty saved answer leave the partial on screen', async () => {
    type Cb = {
      onChunk?: (d: unknown) => void;
      onComplete?: (d: unknown) => void;
    };
    let callbacks: Cb = {};
    const streamSpy = vi.spyOn(ChatApi, 'streamMessage').mockImplementation(((_req: unknown, cb: Cb) => {
      callbacks = cb;
      return new Promise(() => {});
    }) as never);
    seedSlot({ isStreaming: false, runId: null, messages: [] });
    void streamMessageForSlot(SLOT_ID, 'q', { query: 'q' } as never);

    callbacks.onChunk?.({ chunk: 'Partial answer', accumulated: 'Partial answer', citations: [] });
    cancelStreamForSlot(SLOT_ID);
    callbacks.onChunk?.({ chunk: '', accumulated: '', citations: [] });
    const now = new Date().toISOString();
    callbacks.onComplete?.({
      conversation: {
        _id: 'conv-1',
        title: 't',
        messages: [
          { _id: 'u1', messageType: 'user_query', content: 'q', contentFormat: 'MARKDOWN', citations: [], followUpQuestions: [], feedback: [], createdAt: now, updatedAt: now },
          { _id: 'b1', messageType: 'bot_response', content: '', status: 'stopped', contentFormat: 'MARKDOWN', citations: [], followUpQuestions: [], feedback: [], createdAt: now, updatedAt: now },
        ],
      },
    });

    const slot = useChatStore.getState().slots[SLOT_ID];
    const last = slot?.messages[slot.messages.length - 1] as ThreadMessageLike;
    expect(last.content).toEqual([{ type: 'text', text: 'Partial answer' }]);
    expect((last.metadata?.custom as { status?: string }).status).toBe('stopped');
    // Feedback, fork and regenerate render only with the persisted id.
    expect((last.metadata?.custom as { messageId?: string }).messageId).toBe('b1');
    streamSpy.mockRestore();
  });

  it('end to end: a stopped regenerate whose empty reply history drops gets its own row, not the earlier answer', async () => {
    type Cb = {
      onChunk?: (d: unknown) => void;
      onComplete?: (d: unknown) => Promise<void>;
    };
    let callbacks: Cb = {};
    let release: () => void = () => {};
    const regenSpy = vi.spyOn(ChatApi, 'streamRegenerate').mockImplementation(((_c: string, _m: string, cb: Cb) => {
      callbacks = cb;
      return new Promise<void>((resolve) => { release = resolve; });
    }) as never);
    const now = new Date().toISOString();
    const raw = (id: string, messageType: string, content: string, extra: Record<string, unknown> = {}) =>
      ({ _id: id, messageType, content, contentFormat: 'MARKDOWN', citations: [], followUpQuestions: [], feedback: [], createdAt: now, updatedAt: now, ...extra });
    const fetchSpy = vi.spyOn(ChatApi, 'fetchConversation').mockResolvedValue({
      conversation: { id: 'conv-1', title: 't' },
      messages: [
        raw('u0', 'user_query', 'first'),
        raw('b0', 'bot_response', '', { status: 'stopped', parts: [{ type: 'text', text: 'x' }] }),
        raw('u1', 'user_query', 'q'),
        raw('b1', 'bot_response', '', { status: 'stopped' }),
      ],
      pagination: { page: 1, hasNextPage: false },
    } as never);
    const before: ThreadMessageLike[] = [
      { role: 'user', id: 'u0', content: [{ type: 'text', text: 'first' }] },
      { role: 'assistant', id: 'b0', content: [{ type: 'text', text: '' }], metadata: { custom: { messageId: 'b0', status: 'stopped' } } },
      { role: 'user', id: 'u1', content: [{ type: 'text', text: 'q' }] },
      { role: 'assistant', id: 'b1', content: [{ type: 'text', text: 'old answer' }], metadata: { custom: { messageId: 'b1' } } },
    ];
    seedSlot({ isStreaming: false, runId: null, messages: before });
    const run = streamRegenerateForSlot(SLOT_ID, 'b1');
    await vi.waitFor(() => expect(regenSpy).toHaveBeenCalled());

    callbacks.onChunk?.({ chunk: 'Regenerated partial', accumulated: 'Regenerated partial', citations: [] });
    cancelStreamForSlot(SLOT_ID);
    await callbacks.onComplete?.({});
    release();
    await run;

    const slot = useChatStore.getState().slots[SLOT_ID];
    const rows = slot?.messages ?? [];
    const last = rows[rows.length - 1] as ThreadMessageLike;
    expect(last.id).toBe('b1');
    expect(last.content).toEqual([{ type: 'text', text: 'Regenerated partial' }]);
    expect((last.metadata?.custom as { messageId?: string }).messageId).toBe('b1');
    const earlier = rows.find((m) => m.id === 'b0') as ThreadMessageLike;
    expect(earlier.content).not.toEqual([{ type: 'text', text: 'Regenerated partial' }]);
    regenSpy.mockRestore();
    fetchSpy.mockRestore();
  });
  it('R1b: a turn that ends without the saved conversation marks its reloaded question as sent here', async () => {
    const { useComposerFiltersStore } = await import('../stores/composer-filters-store');
    useComposerFiltersStore.getState().reset();
    type Cb = { onComplete?: (d: unknown) => void };
    let callbacks: Cb = {};
    const streamSpy = vi.spyOn(ChatApi, 'streamMessage').mockImplementation(((_req: unknown, cb: Cb) => {
      callbacks = cb;
      return new Promise(() => {});
    }) as never);
    const now = new Date().toISOString();
    const raw = (id: string, messageType: string, extra: Record<string, unknown> = {}) =>
      ({ _id: id, messageType, content: 'x', contentFormat: 'MARKDOWN', citations: [], followUpQuestions: [], feedback: [], createdAt: now, updatedAt: now, ...extra });
    const fetchSpy = vi.spyOn(ChatApi, 'fetchConversation').mockResolvedValue({
      conversation: { id: 'conv-1', title: 't' },
      messages: [
        raw('q2', 'user_query', { appliedFilters: { apps: [], kb: [], people: [{ roles: ['author'], ids: ['u-x'], labels: ['X'] }] } }),
        raw('b2', 'bot_response'),
      ],
      pagination: { page: 1, hasNextPage: false },
    } as never);
    seedSlot({ isStreaming: false, runId: null, messages: [], isOwner: true });
    void streamMessageForSlot(SLOT_ID, 'q', { query: 'q' } as never);
    await vi.waitFor(() => expect(streamSpy).toHaveBeenCalled());

    callbacks.onComplete?.({});
    await vi.waitFor(() => expect(fetchSpy).toHaveBeenCalled());
    await vi.waitFor(() => expect(useComposerFiltersStore.getState().replayedFrom[SLOT_ID]).toBe('q2'));
    streamSpy.mockRestore();
    fetchSpy.mockRestore();
  });
});

describe('cancelStreamForSlot — a run that outlived a reload (this tab streams nothing)', () => {
  const reloaded = (overrides: Partial<ChatSlot> = {}) =>
    seedSlot({
      isStreaming: false,
      runId: null,
      remoteRunInProgress: true,
      remoteRunId: 'server-run',
      ...overrides,
    });

  it('posts one cancel naming the id the loaded question carried', () => {
    reloaded();

    cancelStreamForSlot(SLOT_ID);

    expect(mockedCancelStream).toHaveBeenCalledTimes(1);
    expect(mockedCancelStream).toHaveBeenCalledWith('conv-1', 'server-run', undefined);
    expect(useChatStore.getState().slots[SLOT_ID]?.remoteStopRequested).toBe(true);
  });

  it('forwards the agent id for a scoped agent conversation', () => {
    reloaded({ threadAgentId: 'agent-42' });

    cancelStreamForSlot(SLOT_ID);

    expect(mockedCancelStream).toHaveBeenCalledWith('conv-1', 'server-run', 'agent-42');
  });

  it('sends no second cancel while the first is out or acknowledged, and keeps polling state intact', async () => {
    reloaded();

    cancelStreamForSlot(SLOT_ID);
    cancelStreamForSlot(SLOT_ID);
    await vi.advanceTimersByTimeAsync(30_000);
    cancelStreamForSlot(SLOT_ID);

    expect(mockedCancelStream).toHaveBeenCalledTimes(1);
    const slot = useChatStore.getState().slots[SLOT_ID];
    expect(slot?.remoteRunInProgress).toBe(true);
    expect(slot?.stopping).toBe(false);
  });

  it('frees Stop when the server refused the cancel, since nothing was stopped', async () => {
    mockedCancelStream.mockResolvedValue({ cancelled: false });
    reloaded();

    cancelStreamForSlot(SLOT_ID);
    await vi.advanceTimersByTimeAsync(0);

    expect(useChatStore.getState().slots[SLOT_ID]?.remoteStopRequested).toBe(false);
  });

  it('frees Stop when the request failed', async () => {
    mockedCancelStream.mockRejectedValue(new Error('network down'));
    vi.spyOn(console, 'warn').mockImplementation(() => undefined);
    reloaded();

    cancelStreamForSlot(SLOT_ID);
    await vi.advanceTimersByTimeAsync(0);

    expect(useChatStore.getState().slots[SLOT_ID]?.remoteStopRequested).toBe(false);
  });

  it('does nothing without an id to name or a conversation', () => {
    reloaded({ remoteRunId: null });
    cancelStreamForSlot(SLOT_ID);
    reloaded({ convId: null });
    cancelStreamForSlot(SLOT_ID);
    reloaded({ remoteRunInProgress: false });
    cancelStreamForSlot(SLOT_ID);

    expect(mockedCancelStream).not.toHaveBeenCalled();
  });
});

describe('streamMessageForSlot — temporary chat stays off the sidebar', () => {
  it('does not enqueue a pending sidebar row when the slot is a temporary chat', async () => {
    const streamSpy = vi.spyOn(ChatApi, 'streamMessage').mockResolvedValue(undefined);
    useChatStore.setState({ pendingConversations: {} });
    seedSlot({
      convId: null,
      isTemp: true,
      isTemporaryChat: true,
      isStreaming: false,
      runId: null,
      messages: [],
    });

    await streamMessageForSlot(SLOT_ID, 'hello', { query: 'hello' } as never);

    expect(useChatStore.getState().pendingConversations).toEqual({});
    streamSpy.mockRestore();
  });

  it('still enqueues a pending sidebar row for a normal new chat', async () => {
    const streamSpy = vi.spyOn(ChatApi, 'streamMessage').mockResolvedValue(undefined);
    useChatStore.setState({ pendingConversations: {} });
    seedSlot({
      convId: null,
      isTemp: true,
      isTemporaryChat: false,
      isStreaming: false,
      runId: null,
      messages: [],
    });

    await streamMessageForSlot(SLOT_ID, 'hello', { query: 'hello' } as never);

    expect(useChatStore.getState().pendingConversations[SLOT_ID]).toBeTruthy();
    streamSpy.mockRestore();
  });

  it('does not insert a Recents row when a temporary chat completes', async () => {
    type Cb = { onComplete?: (d: unknown) => void | Promise<void> };
    let callbacks: Cb = {};
    const streamSpy = vi.spyOn(ChatApi, 'streamMessage').mockImplementation(((_req: unknown, cb: Cb) => {
      callbacks = cb;
      return Promise.resolve();
    }) as never);
    useChatStore.setState({ pendingConversations: {}, conversations: [] });
    seedSlot({
      convId: null,
      isTemp: true,
      isTemporaryChat: true,
      isStreaming: false,
      runId: null,
      messages: [],
    });

    await streamMessageForSlot(SLOT_ID, 'hello', { query: 'hello' } as never);
    const now = new Date().toISOString();
    await callbacks.onComplete?.({
      conversation: {
        _id: 'temp-conv-1',
        title: 'Temporary chat',
        createdAt: now,
        updatedAt: now,
        isShared: false,
        messages: [
          { _id: 'u1', messageType: 'user_query', content: 'hello', contentFormat: 'MARKDOWN', citations: [], followUpQuestions: [], feedback: [], createdAt: now, updatedAt: now },
          { _id: 'b1', messageType: 'bot_response', content: 'hi', contentFormat: 'MARKDOWN', citations: [], followUpQuestions: [], feedback: [], createdAt: now, updatedAt: now },
        ],
      },
    });

    expect(useChatStore.getState().conversations.map((c) => c.id)).not.toContain('temp-conv-1');
    expect(useChatStore.getState().slots[SLOT_ID]?.convId).toBe('temp-conv-1');
    streamSpy.mockRestore();
  });

  it('still inserts a Recents row when a normal new chat completes', async () => {
    type Cb = { onComplete?: (d: unknown) => void | Promise<void> };
    let callbacks: Cb = {};
    const streamSpy = vi.spyOn(ChatApi, 'streamMessage').mockImplementation(((_req: unknown, cb: Cb) => {
      callbacks = cb;
      return Promise.resolve();
    }) as never);
    useChatStore.setState({ pendingConversations: {}, conversations: [] });
    seedSlot({
      convId: null,
      isTemp: true,
      isTemporaryChat: false,
      isStreaming: false,
      runId: null,
      messages: [],
    });

    await streamMessageForSlot(SLOT_ID, 'hello', { query: 'hello' } as never);
    const now = new Date().toISOString();
    await callbacks.onComplete?.({
      conversation: {
        _id: 'real-conv-1',
        title: 'Hello',
        createdAt: now,
        updatedAt: now,
        isShared: false,
        messages: [
          { _id: 'u1', messageType: 'user_query', content: 'hello', contentFormat: 'MARKDOWN', citations: [], followUpQuestions: [], feedback: [], createdAt: now, updatedAt: now },
          { _id: 'b1', messageType: 'bot_response', content: 'hi', contentFormat: 'MARKDOWN', citations: [], followUpQuestions: [], feedback: [], createdAt: now, updatedAt: now },
        ],
      },
    });

    expect(useChatStore.getState().conversations.map((c) => c.id)).toContain('real-conv-1');
    streamSpy.mockRestore();
  });
});
