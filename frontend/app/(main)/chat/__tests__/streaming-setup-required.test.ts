/**
 * A send refused because the workspace is not set up (424 SETUP_REQUIRED) opens the setup card holding the question,
 * and leaves the thread as it was: no failed row, no toast. Any other refusal keeps the failed row.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { installMemoryStorage, jsonResponse, jwtExpiringIn } from '@/lib/api/__tests__/sse-response';
import type { StreamChatRequest } from '../types';

installMemoryStorage();

const config = vi.hoisted(() => ({ chatExtension: null as unknown, chatSlots: null as unknown }));
vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  const rules = await vi.importActual<typeof import('@/app/(main)/chat/approval-ask-rules')>('@/app/(main)/chat/approval-ask-rules');
  const runErrors = await vi.importActual<typeof import('@/app/(main)/chat/run-error-extras')>('@/app/(main)/chat/run-error-extras');
  return {
    useAuthStore: auth.useAuthStore,
    approvalAskRules: rules.approvalAskRules,
    runErrorExtras: runErrors.runErrorExtras,
    logoutAndRedirect: vi.fn(),
    get chatExtension() {
      return config.chatExtension;
    },
    get chatSlots() {
      return config.chatSlots;
    },
  };
});

const { defaultChatExtension, defaultChatSlots } = await import('../chat-extension');
config.chatExtension = defaultChatExtension;
config.chatSlots = defaultChatSlots;
const { useAuthStore } = await import('@/lib/store/auth-store');
const { useChatStore } = await import('../store');
const { useToastStore } = await import('@/lib/store/toast-store');
const { useSetupRequiredStore } = await import('@/lib/store/setup-required-store');
const { ATTACHMENT_ONLY_STREAM_QUERY } = await import('../runtime');
const { streamMessageForSlot } = await import('../streaming');

const fetchMock = vi.fn<typeof fetch>();
const initialState = useChatStore.getState();
const QUESTION = 'What is our leave policy?';

const setupRefusal = () =>
  jsonResponse(424, { error: { code: 'SETUP_REQUIRED', message: 'Set up an AI model first.', details: { missing: ['llm'] } } });

function chat(): string {
  const slotId = useChatStore.getState().createSlot('conv-1');
  useChatStore.getState().updateSlot(slotId, { isInitialized: true, isOwner: true, messages: [] });
  useChatStore.setState({ activeSlotId: slotId });
  return slotId;
}

const send = (slotId: string, query: string) =>
  streamMessageForSlot(slotId, query, { query, chatMode: 'agent' } as unknown as StreamChatRequest);

const failedRows = (slotId: string) =>
  useChatStore.getState().slots[slotId].messages.filter((m) => (m.metadata?.custom as { failed?: boolean } | undefined)?.failed);

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal('fetch', fetchMock);
  useAuthStore.setState({ accessToken: jwtExpiringIn(3600), refreshToken: 'r' });
  useChatStore.setState({ ...initialState, slots: {}, activeSlotId: null, pendingConversations: {}, conversations: [] });
  useToastStore.getState().clearAll();
  useSetupRequiredStore.setState({ missing: [], held: null, composers: 0 });
  window.sessionStorage.clear();
  window.history.replaceState(null, '', '/chat/');
  vi.spyOn(console, 'error').mockImplementation(() => {});
  vi.spyOn(console, 'warn').mockImplementation(() => {});
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('a send refused for missing setup', () => {
  it('opens the setup card holding the question, stops streaming, and adds no failed row or toast', async () => {
    const slotId = chat();
    fetchMock.mockResolvedValueOnce(setupRefusal());
    await send(slotId, QUESTION);

    expect(useSetupRequiredStore.getState().missing).toEqual(['llm']);
    expect(useSetupRequiredStore.getState().held).toEqual({ slotId, question: QUESTION });
    const slot = useChatStore.getState().slots[slotId];
    expect(slot.isStreaming).toBe(false);
    expect(slot.messages).toEqual([]);
    expect(useToastStore.getState().toasts).toEqual([]);
  });

  it('leaves no "Generating chat…" row in the sidebar for a new chat the server never made', async () => {
    const slotId = useChatStore.getState().createSlot(null);
    useChatStore.getState().updateSlot(slotId, { isInitialized: true, isOwner: true, messages: [] });
    useChatStore.setState({ activeSlotId: slotId });
    fetchMock.mockResolvedValueOnce(setupRefusal());
    await send(slotId, QUESTION);

    expect(useSetupRequiredStore.getState().missing).toEqual(['llm']);
    expect(useChatStore.getState().pendingConversations[slotId]).toBeUndefined();
  });

  it('keeps an earlier held question in the queue when another one is refused', async () => {
    const slotId = chat();
    fetchMock.mockResolvedValueOnce(setupRefusal()).mockResolvedValueOnce(setupRefusal());
    await send(slotId, QUESTION);
    await send(slotId, 'And the travel policy?');

    expect(useSetupRequiredStore.getState().held?.question).toBe('And the travel policy?');
    expect(JSON.stringify(useChatStore.getState().slots[slotId])).toContain(QUESTION);
  });

  it('keeps the gates the question was asked with, and what this person cannot set', async () => {
    const slotId = chat();
    fetchMock.mockResolvedValueOnce(
      jsonResponse(424, { error: { code: 'SETUP_REQUIRED', message: 'Set up first.', details: { missing: ['embedding'], locked: ['embedding'] } } }),
    );
    await streamMessageForSlot(slotId, QUESTION, { query: QUESTION, chatMode: 'agent', gates: { dryRun: true }, codingEngine: 'engine-1' } as unknown as StreamChatRequest);

    expect(useSetupRequiredStore.getState().held?.turn).toEqual({ gates: { dryRun: true }, codingEngine: 'engine-1' });
    expect(useSetupRequiredStore.getState().locked).toEqual(['embedding']);

    // Another refusal takes the card: the gated question waits in the queue with its gates.
    fetchMock.mockResolvedValueOnce(setupRefusal());
    await send(slotId, 'And the travel policy?');
    expect(useChatStore.getState().slots[slotId].queue?.[0].turn).toEqual({ gates: { dryRun: true }, codingEngine: 'engine-1' });
  });

  it('holds no question for an attachment-only send', async () => {
    const slotId = chat();
    fetchMock.mockResolvedValueOnce(setupRefusal());
    await send(slotId, ATTACHMENT_ONLY_STREAM_QUERY);

    expect(useSetupRequiredStore.getState().missing).toEqual(['llm']);
    expect(useSetupRequiredStore.getState().held).toBeNull();
  });

  it('leaves any other refusal to the failed row', async () => {
    const slotId = chat();
    fetchMock.mockResolvedValueOnce(jsonResponse(500, { error: { code: 'INTERNAL_ERROR', message: 'boom' } }));
    await send(slotId, QUESTION);

    expect(useSetupRequiredStore.getState().missing).toEqual([]);
    expect(failedRows(slotId)).toHaveLength(1);
  });
});
