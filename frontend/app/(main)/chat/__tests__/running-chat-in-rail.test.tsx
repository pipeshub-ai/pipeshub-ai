/**
 * A question in a chat that is not among the newest: its row leads Your chats while the answer runs, so it is still
 * there once the person opens another chat, not only when the answer ends. Only `fetch` is faked.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { act, cleanup, render, screen } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installMemoryStorage, jwtExpiringIn, sseFrame } from '@/lib/api/__tests__/sse-response';
import type { Conversation, StreamChatRequest } from '../types';

installMemoryStorage();

const address = vi.hoisted(() => ({ search: '' }));
vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => new URLSearchParams(address.search),
  usePathname: () => '/chat/',
}));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false, useIsBelowDesktop: () => false }));
vi.mock('../sidebar/chat-section-element', () => ({
  ChatSectionElement: ({ conversation }: { conversation: Conversation }) => <div data-testid="row">{conversation.id}</div>,
  GeneratingTitleItem: () => <div data-testid="row">Generating</div>,
  ChatDotMark: () => null,
  StartChatButton: () => null,
  ChatItemSkeleton: () => null,
}));
vi.mock('@/config', async (importOriginal) => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  return { ...(await importOriginal<typeof import('@/config')>()), useAuthStore: auth.useAuthStore, logoutAndRedirect: vi.fn() };
});

const { useAuthStore } = await import('@/lib/store/auth-store');
const { useChatStore } = await import('../store');
const { followDurableRunInSlot, streamMessageForSlot, streamRegenerateForSlot } = await import('../streaming');
const { ChatSections } = await import('../sidebar/chat-sections');

const fetchMock = vi.fn<typeof fetch>();
const MIN = 60 * 1000;
const chat = (id: string, minutesAgo: number): Conversation => ({
  id,
  title: id,
  createdAt: '2026-01-01T00:00:00.000Z',
  updatedAt: '2026-01-01T00:00:00.000Z',
  isShared: false,
  sharedWith: [],
  lastActivityAt: Date.now() - minutesAgo * MIN,
});
const rows = () => screen.queryAllByTestId('row').map((row) => row.textContent);

let frames: ReadableStreamDefaultController<Uint8Array>;

function openChat(id: string, slot: Parameters<ReturnType<typeof useChatStore.getState>['updateSlot']>[1] = {}): string {
  address.search = `conversationId=${id}`;
  const store = useChatStore.getState();
  const slotId = store.createSlot(id);
  store.setActiveSlot(slotId);
  store.updateSlot(slotId, { messages: [], rawMessages: [], hasLoaded: true, ...slot });
  return slotId;
}

/** Asks in the open chat `id`; the answer stays open until the test ends. */
async function ask(id: string, slot: Parameters<typeof openChat>[1] = {}) {
  const slotId = openChat(id, slot);
  const request = { query: 'q', modelKey: 'm1', modelName: 'gpt-5', chatMode: 'quick', filters: { apps: [], kb: [] }, conversationId: id };
  await act(async () => {
    void streamMessageForSlot(slotId, 'q', request as StreamChatRequest);
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalled());
  });
}

const sends = (...sent: Array<[string, Record<string, unknown>]>) =>
  act(async () => {
    for (const [type, body] of sent) frames.enqueue(new TextEncoder().encode(sseFrame(type, { type, ...body })));
    await new Promise((resolve) => setTimeout(resolve, 20));
  });
/** The server's first frame, which it can send before it saves the question. */
const named = (id: string) => sends(['CUSTOM', { name: 'conversation_created', value: { conversationId: id } }]);
/** The first of the answer: the question is saved by then. */
const answering = () =>
  sends(
    ['TEXT_MESSAGE_START', { messageId: 'm1', role: 'assistant' }],
    ['TEXT_MESSAGE_CONTENT', { messageId: 'm1', delta: 'Once' }],
    ['TEXT_MESSAGE_CONTENT', { messageId: 'm1', delta: ' upon' }],
  );

beforeEach(() => {
  address.search = '';
  fetchMock.mockReset();
  fetchMock.mockImplementation(
    async () =>
      new Response(
        new ReadableStream<Uint8Array>({
          start: (controller) => {
            frames = controller;
          },
        }),
        { status: 200, headers: { 'Content-Type': 'text/event-stream' } },
      ),
  );
  vi.stubGlobal('fetch', fetchMock);
  useAuthStore.setState({ accessToken: jwtExpiringIn(3600), refreshToken: 'r' });
  useChatStore.getState().reset();
  useChatStore.setState({
    conversations: Array.from({ length: 7 }, (_, i) => chat(`c${String(i + 1)}`, i + 1)),
    sharedConversations: [],
    isConversationsLoading: false,
  });
});

afterEach(() => {
  for (const slot of Object.values(useChatStore.getState().slots)) slot.abortController?.abort();
  cleanup();
  vi.unstubAllGlobals();
});

describe('a question in a chat past the newest five', () => {
  it('leads Your chats at once, and stays there when another chat is opened', async () => {
    const view = render(<ChatSections key="c7" onOpenMoreChats={() => {}} />);
    await ask('c7');
    address.search = 'conversationId=c1';
    view.rerender(<ChatSections key="c1" onOpenMoreChats={() => {}} />);

    expect(rows()).toEqual(['c7', 'c1', 'c2', 'c3', 'c4']);
  });

  it('leads them too when its first question failed and it is asked again', async () => {
    render(<ChatSections onOpenMoreChats={() => {}} />);
    await ask('c7', { isTemp: true });

    expect(useChatStore.getState().conversations[0].id).toBe('c7');
  });

  it('leads them when its answer is asked for again', async () => {
    const slotId = openChat('c7');
    await act(async () => {
      void streamRegenerateForSlot(slotId, 'm0', { modelKey: 'm1', modelName: 'gpt-5', modelFriendlyName: 'GPT' } as never);
      await vi.waitFor(() => expect(fetchMock).toHaveBeenCalled());
    });

    expect(useChatStore.getState().conversations[0].id).toBe('c7');
  });

  it('has the lists read again, once, when none holds the chat: on the answer, as the question may not be saved before', async () => {
    const before = useChatStore.getState().conversationsVersion;
    await ask('from-more');
    await named('from-more');
    expect(useChatStore.getState().conversationsVersion).toBe(before);

    await answering();
    expect(useChatStore.getState().conversationsVersion).toBe(before + 1);
  });

  it('has them read again too when its answer is asked for again', async () => {
    const before = useChatStore.getState().conversationsVersion;
    const slotId = openChat('from-more');
    await act(async () => {
      void streamRegenerateForSlot(slotId, 'm0', { modelKey: 'm1', modelName: 'gpt-5', modelFriendlyName: 'GPT' } as never);
      await vi.waitFor(() => expect(fetchMock).toHaveBeenCalled());
    });
    await answering();

    expect(useChatStore.getState().conversationsVersion).toBe(before + 1);
  });

  it('has them read again when the new answer opens with a question card', async () => {
    const before = useChatStore.getState().conversationsVersion;
    const slotId = openChat('from-more');
    await act(async () => {
      void streamRegenerateForSlot(slotId, 'm0', { modelKey: 'm1', modelName: 'gpt-5', modelFriendlyName: 'GPT' } as never);
      await vi.waitFor(() => expect(fetchMock).toHaveBeenCalled());
    });
    const toolData = { name: 'ask_user_question', questions: [{ question: 'Which region?', options: [] }] };
    await sends(['CUSTOM', { name: 'ask_user_question', value: { status: 'success', toolData } }]);

    expect(useChatStore.getState().conversationsVersion).toBe(before + 1);
  });

  it('leads them, or has them read again, when a command starts a run', async () => {
    const before = useChatStore.getState().conversationsVersion;
    void followDurableRunInSlot(openChat('c7'), undefined, 'c7', 'run-1', '/run ls');
    expect(useChatStore.getState().conversations[0].id).toBe('c7');
    expect(useChatStore.getState().conversationsVersion).toBe(before);

    void followDurableRunInSlot(openChat('from-more'), undefined, 'from-more', 'run-2', '/run ls');
    expect(useChatStore.getState().conversationsVersion).toBe(before + 1);
  });

  it('reads nothing again for a listed chat, nor for a temporary one, which no list holds', async () => {
    const before = useChatStore.getState().conversationsVersion;
    await ask('c7');
    await answering();
    fetchMock.mockClear();
    await ask('temporary', { isTemporaryChat: true });
    await answering();

    expect(useChatStore.getState().conversationsVersion).toBe(before);
  });
});
