/**
 * A reload reads the chat's history and the feature flags side by side. The history may answer first, and only the
 * flags say whether a run in flight is followed: the chat waits for them instead of taking "not loaded" for a no.
 */
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { installMemoryStorage, jwtExpiringIn, sseResponse } from '@/lib/api/__tests__/sse-response';
import { RUN_ID, SESSION_ID, completedRun, toWire } from './durable-frames';

installMemoryStorage('localStorage');
installMemoryStorage('sessionStorage');

vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  const { defaultChatExtension } = await vi.importActual<typeof import('@/app/(main)/chat/chat-extension')>('@/app/(main)/chat/chat-extension');
  return { useAuthStore: auth.useAuthStore, logoutAndRedirect: vi.fn(), chatExtension: defaultChatExtension };
});

const { useAuthStore } = await import('@/config');
const { useFeatureFlagsStore } = await import('@/lib/store/feature-flags-store');
const { useChatStore } = await import('../store');
const { resumeActiveDurableRunForSlot } = await import('../streaming');
const { fakeApi } = await import('@/lib/api/__tests__/fake-api');

const AGENT = 'agent-1';
const STREAM_URL = `/api/v1/agents/${AGENT}/conversations/${SESSION_ID}/runs/${RUN_ID}/stream`;
const fetchMock = vi.fn<typeof fetch>();
const initialChat = useChatStore.getState();
const followed = () => fetchMock.mock.calls.map((call) => String(call[0]));
/** Long enough for a follow that was let through to reach the wire. */
const settle = () => new Promise((done) => setTimeout(done, 20));

/** The flags' answer, as the store writes it. */
function flagsAnswer(resumeInFlightRuns: boolean): void {
  useFeatureFlagsStore.setState({
    flags: {},
    readFailed: false,
    agentHarness: { useHarness: resumeInFlightRuns, harnessMajor: 2, reason: 'x', resumeInFlightRuns, harnessOn: resumeInFlightRuns },
  });
}

/** The chat as the history load leaves it while its run goes on, asking to follow that run. */
function openRunningChat(): { slotId: string; asked: Promise<void> } {
  const slotId = useChatStore.getState().createSlot(SESSION_ID);
  useChatStore.setState({ activeSlotId: slotId });
  useChatStore.getState().updateSlot(slotId, {
    isInitialized: true,
    remoteRunInProgress: true,
    messages: [{ role: 'user', content: [{ type: 'text', text: 'Question' }] }],
  });
  return { slotId, asked: resumeActiveDurableRunForSlot(slotId, AGENT, SESSION_ID, RUN_ID) };
}

beforeEach(() => {
  fetchMock.mockReset();
  fetchMock.mockImplementation(async (_url, init) => sseResponse({ chunks: [toWire(completedRun())], signal: init?.signal }));
  vi.stubGlobal('fetch', fetchMock);
  fakeApi({});
  useAuthStore.setState({ accessToken: jwtExpiringIn(3600) });
  useChatStore.setState({ ...initialChat, slots: {}, activeSlotId: null, pendingConversations: {}, conversations: [] });
  useFeatureFlagsStore.setState(useFeatureFlagsStore.getInitialState(), true);
  vi.spyOn(console, 'info').mockImplementation(() => {});
  vi.spyOn(console, 'warn').mockImplementation(() => {});
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('a reloaded chat whose run goes on', () => {
  it('follows the run once the flags answer after the history', async () => {
    const { asked } = openRunningChat();
    await settle();
    expect(followed()).toEqual([]);

    flagsAnswer(true);
    await asked;
    expect(followed()).toEqual([STREAM_URL]);
  });

  it('follows it at once when the flags were there first', async () => {
    flagsAnswer(true);
    await openRunningChat().asked;
    expect(followed()).toEqual([STREAM_URL]);
  });

  it('does not follow it when the flags say no', async () => {
    const { asked } = openRunningChat();
    flagsAnswer(false);
    await asked;
    expect(followed()).toEqual([]);
  });

  it('does not take a failed first read for a no: a later answer decides', async () => {
    const { asked } = openRunningChat();
    useFeatureFlagsStore.setState({ flags: {}, readFailed: true, retrying: true });
    await settle();
    expect(followed()).toEqual([]);

    flagsAnswer(true);
    await asked;
    expect(followed()).toEqual([STREAM_URL]);
  });

  it('is not followed while another chat is open, and is when the person comes back to it', async () => {
    const { slotId, asked } = openRunningChat();
    useChatStore.setState({ activeSlotId: null });
    flagsAnswer(true);
    await settle();
    expect(followed()).toEqual([]);

    useChatStore.setState({ activeSlotId: slotId });
    await asked;
    expect(followed()).toEqual([STREAM_URL]);
  });

  it.each<[string, (slotId: string) => void]>([
    ['the run ended meanwhile', (id) => useChatStore.getState().updateSlot(id, { remoteRunInProgress: false })],
    ['the history is loaded anew', () => useChatStore.getState().invalidateConversation(SESSION_ID)],
    ['the chat writes an answer itself', (id) => useChatStore.getState().updateSlot(id, { isStreaming: true })],
    ['the chat was dropped', () => useChatStore.getState().reset()],
  ])('is not followed when %s', async (_why, change) => {
    const { slotId, asked } = openRunningChat();
    change(slotId);
    await asked;
    flagsAnswer(true);
    await settle();
    expect(followed()).toEqual([]);
  });

  it('is followed once, however often the flags answer', async () => {
    const { asked } = openRunningChat();
    flagsAnswer(true);
    flagsAnswer(true);
    await asked;
    flagsAnswer(true);
    await settle();
    expect(followed()).toEqual([STREAM_URL]);
  });

  it.each([
    ['anew', () => useChatStore.getState().invalidateConversation(SESSION_ID)],
    ['twice', () => {}],
  ])('is followed once when the history is loaded %s before the flags answer', async (_how, before) => {
    const { slotId, asked } = openRunningChat();
    before();
    useChatStore.getState().updateSlot(slotId, { isInitialized: true, remoteRunInProgress: true });
    const askedAgain = resumeActiveDurableRunForSlot(slotId, AGENT, SESSION_ID, RUN_ID);
    flagsAnswer(true);
    await Promise.all([asked, askedAgain]);
    await settle();
    expect(followed()).toEqual([STREAM_URL]);
  });

  it('the page leaves that question to the follow, which can wait', () => {
    const page = readFileSync(resolve(__dirname, '../page.tsx'), 'utf8');
    expect(page.includes('resumeActiveDurableRunForSlot(')).toBe(true);
    expect(page.includes('selectAgentHarnessResumeEnabled')).toBe(false);
  });
});
