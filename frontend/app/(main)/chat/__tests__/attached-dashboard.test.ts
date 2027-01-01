/** "Edit in chat" on the wire: which turns name the dashboard, and what a person keeps when the server refuses one. `fetch` is faked. */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { installMemoryStorage, jsonResponse, jwtExpiringIn, sseFrame, sseResponse } from '@/lib/api/__tests__/sse-response';
import type { ConversationMessage, MessagePart } from '../types';

installMemoryStorage();
vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  const { defaultChatExtension } = await vi.importActual<typeof import('@/app/(main)/chat/chat-extension')>('@/app/(main)/chat/chat-extension');
  return { ...auth, logoutAndRedirect: vi.fn(), chatExtension: defaultChatExtension };
});

const { useAuthStore } = await import('@/lib/store/auth-store');
const { useToastStore } = await import('@/lib/store/toast-store');
const { fakeApi } = await import('@/lib/api/__tests__/fake-api');
const { useChatStore } = await import('../store');
const { streamMessageForSlot, streamRegenerateForSlot } = await import('../streaming');
const { buildStreamChatRequestForSlot, getThreadMessagePlainText, loadHistoricalMessages } = await import('../runtime');
const { attachedDashboardOf } = await import('../attached-dashboard');

const fetchMock = vi.fn<typeof fetch>();
const initialState = useChatStore.getState();
const MODEL = { modelKey: 'm1', modelName: 'gpt-5', modelFriendlyName: 'GPT-5' };
const Q = 'Show only what is late';
const PROPOSAL: MessagePart = { type: 'dashboard_proposal', proposalId: 'dpr_1', definition: { title: 'Payments' }, dashboardId: 'd-9', baseVersion: 3 };

const slot = (id: string) => useChatStore.getState().slots[id];
const bodies = () => fetchMock.mock.calls.map(([, init]) => JSON.parse(String(init?.body)) as Record<string, unknown>);
const texts = (id: string) => slot(id).messages.map(getThreadMessagePlainText);
const row = (over: Partial<ConversationMessage>) => ({
  _id: 'm', messageType: 'user_query', content: '', contentFormat: 'MARKDOWN', citations: [], followUpQuestions: [], feedback: [],
  createdAt: '2026-09-18T00:00:00.000Z', updatedAt: '2026-09-18T00:00:00.000Z', ...over,
}) as ConversationMessage;

function newChat(over: object = {}) {
  const slotId = useChatStore.getState().createSlot(null);
  useChatStore.getState().updateSlot(slotId, { isInitialized: true, hasLoaded: true, ...over });
  useChatStore.setState({ activeSlotId: slotId });
  return slotId;
}
/** A stored chat whose last answer has `parts`. */
function storedChat(parts: MessagePart[] = [], over: object = {}) {
  const rows = [row({ _id: 'u1', content: 'Hello' }), row({ _id: 'a1', messageType: 'bot_response', content: 'Hi there.', parts } as Partial<ConversationMessage>)];
  const slotId = useChatStore.getState().createSlot('conv-1');
  useChatStore.getState().updateSlot(slotId, { messages: loadHistoricalMessages(rows).messages, rawMessages: rows, isInitialized: true, hasLoaded: true, ...over });
  useChatStore.setState({ activeSlotId: slotId });
  return slotId;
}
const ask = (slotId: string) => streamMessageForSlot(slotId, Q, { ...buildStreamChatRequestForSlot(slotId, Q)!, ...MODEL });
const answers = () => fetchMock.mockImplementation(async (_url, init) => sseResponse({ chunks: [sseFrame('RUN_FINISHED', { type: 'RUN_FINISHED' })], signal: init?.signal }));
const refuses = (status: number, reasonCode?: string) =>
  fetchMock.mockImplementation(async () => jsonResponse(status, { error: { code: 'HTTP', message: 'secret words', ...(reasonCode ? { reasonCode } : {}) } }));

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal('fetch', fetchMock);
  fakeApi({});
  useAuthStore.setState({ accessToken: jwtExpiringIn(7200), refreshToken: 'r' });
  useChatStore.setState({ ...initialState, slots: {}, activeSlotId: null, pendingConversations: {}, conversations: [] });
  useToastStore.getState().clearAll();
  vi.spyOn(console, 'error').mockImplementation(() => {});
  vi.spyOn(console, 'warn').mockImplementation(() => {});
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('which dashboard a turn is about', () => {
  const of = (chat: object, address: string | null = 'd-1') =>
    attachedDashboardOf({ slots: { s: { convId: null, ...chat } as never }, addressDashboardId: address }, 's');

  it.each([
    ['the one of the address, in a new chat', {}, 'd-1'],
    ['its own, whatever the address says', { dashboardId: 'd-2' }, 'd-2'],
    ['none, once it was taken away', { dashboardId: null }, null],
    ['none of the address in a stored chat', { convId: 'c' }, null],
    ['its own in a stored chat', { convId: 'c', dashboardId: 'd-2' }, 'd-2'],
    ['none with an agent', { threadAgentId: 'a', dashboardId: 'd-2' }, null],
  ])('%s', (_what, chat, expected) => {
    expect(of(chat)).toBe(expected);
  });
});

describe('a turn about a dashboard', () => {
  it('names it with the first question and with every one after', async () => {
    useChatStore.setState({ addressDashboardId: 'd-1' });
    const slotId = newChat();
    answers();
    await ask(slotId);
    // The address is the chat's own by now.
    useChatStore.setState({ addressDashboardId: null });
    await ask(slotId);
    expect(bodies().map((body) => body.dashboardId)).toEqual(['d-1', 'd-1']);
  });

  it('is an ordinary one without, and with an agent', async () => {
    answers();
    await ask(newChat());
    useChatStore.setState({ addressDashboardId: 'd-1' });
    expect(buildStreamChatRequestForSlot(newChat({ threadAgentId: 'agent-1' }), Q)).not.toHaveProperty('dashboardId');
    expect(bodies()[0]).not.toHaveProperty('dashboardId');
  });

  it.each([
    [404, 'dashboard_not_found', 'gone'],
    [409, 'newer_version', 'newer'],
    [409, 'not_all_visible', 'hidden'],
    [503, 'unavailable', 'later'],
  ])('that is refused with %s %s gives the question back to the box, and says why at the dashboard', async (status, reasonCode, problem) => {
    refuses(status, reasonCode);
    const slotId = storedChat([], { dashboardId: 'd-1' });
    await ask(slotId);
    expect(slot(slotId)).toMatchObject({ isStreaming: false, composerRestore: Q, dashboardId: 'd-1', dashboardProblem: problem });
    expect(texts(slotId)).toEqual(['Hello', 'Hi there.']);
    expect(useToastStore.getState().toasts).toEqual([]);

    answers();
    await ask(slotId);
    expect(slot(slotId).dashboardProblem).toBeNull();
  });

  it('is known to be refused by its reason alone, though the sentence with it is not one for a person', async () => {
    fetchMock.mockImplementation(async () => jsonResponse(404, { error: { code: 'HTTP_NOT_FOUND', message: 'Not found', reasonCode: 'dashboard_not_found' } }));
    const slotId = storedChat([], { dashboardId: 'd-1' });
    await ask(slotId);
    expect(slot(slotId)).toMatchObject({ composerRestore: Q, dashboardProblem: 'gone' });
  });

  it('whose chat is gone is a failed question, and says nothing of the dashboard', async () => {
    refuses(404);
    const slotId = storedChat([], { dashboardId: 'd-1' });
    await ask(slotId);
    expect(slot(slotId)).toMatchObject({ isStreaming: false, dashboardId: 'd-1' });
    expect(slot(slotId).dashboardProblem ?? null).toBeNull();
  });

  it('of a new chat that is refused leaves no chat behind', async () => {
    refuses(404, 'dashboard_not_found');
    useChatStore.setState({ addressDashboardId: 'd-1' });
    const slotId = newChat();
    await ask(slotId);
    expect(slot(slotId)).toMatchObject({ convId: null, messages: [], composerRestore: Q, dashboardProblem: 'gone' });
    expect(useChatStore.getState().pendingConversations).toEqual({});
  });

  it.each([[409, 'something_else'], [503, undefined]])('that fails for another reason (%s %s) stays a failed turn', async (status, reasonCode) => {
    refuses(status, reasonCode);
    const slotId = storedChat([], { dashboardId: 'd-1' });
    await ask(slotId);
    expect(slot(slotId).dashboardProblem).toBeNull();
    expect(texts(slotId)).toContain(Q);
    useChatStore.setState({ slots: {}, activeSlotId: null });
    refuses(404);
    const plain = storedChat();
    await ask(plain);
    expect(slot(plain).dashboardProblem).toBeUndefined();
    expect(texts(plain)).toContain(Q);
  });
});

describe('an answer that is written again', () => {
  const again = (slotId: string) => streamRegenerateForSlot(slotId, 'a1', MODEL, 'quick', { apps: [], kb: [] });

  it('is about the dashboard it changed, also in a chat opened anew', async () => {
    answers();
    await again(storedChat([PROPOSAL]));
    expect(bodies()[0].dashboardId).toBe('d-9');
  });

  it('and is refused keeps the answer, and shows the dashboard with the reason; taken away, it is about none', async () => {
    refuses(404, 'dashboard_not_found');
    const slotId = storedChat([PROPOSAL]);
    await again(slotId);
    expect(slot(slotId)).toMatchObject({ isStreaming: false, dashboardId: 'd-9', dashboardProblem: 'gone' });
    expect(texts(slotId)).toEqual(['Hello', 'Hi there.']);
    expect(useToastStore.getState().toasts).toEqual([]);

    useChatStore.getState().updateSlot(slotId, { dashboardId: null, dashboardProblem: null });
    answers();
    await again(slotId);
    expect(bodies()[1]).not.toHaveProperty('dashboardId');
  });

  it('else about the one that is attached, else about none', async () => {
    answers();
    await again(storedChat([], { dashboardId: 'd-1' }));
    useChatStore.setState({ slots: {}, activeSlotId: null });
    await again(storedChat());
    expect(bodies().map((body) => body.dashboardId)).toEqual(['d-1', undefined]);
  });
});
