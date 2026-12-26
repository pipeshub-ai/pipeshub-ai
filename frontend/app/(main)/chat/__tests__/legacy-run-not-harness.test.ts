/**
 * An answer today's loop wrote names its run too (the run id it streamed under), but the durable harness has no such
 * run. After each answer the browser took that id for a harness run and read it: `GET …/runs/:runId` answered 404,
 * and the version read showed a "Not found: Agent run not found" toast under an answer that had arrived fine. A saved
 * answer's run is the harness's only in a conversation the server runs on the harness (`durable`); a run this tab
 * followed live is the harness's by its first frame. A real harness run that is gone reads quietly.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { renderHook, waitFor } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn() }));
vi.mock('@/lib/api', () => ({ apiClient: api, streamSSEGet: vi.fn() }));

const { useChatStore } = await import('../store');
const { useMessageRun } = await import('../components/activity-panel/use-activity-run');
const { activityRun } = await import('../activity');
const { conversationHarness } = await import('../assistant-harness');
const { loadHistoricalMessages } = await import('../runtime');
const { resetRunAgentVersions, useRunAgentVersion } = await import('../hooks/use-run-agent-version');
import type { ConversationMessage } from '../types';

const AGENT = 'service-agent';
const SESSION = 'conv-legacy';
const initialState = useChatStore.getState();

// What the conversation GET returns for a chat today's loop answered: every row names the run it streamed under.
const rows = [
  { _id: 'u1', messageType: 'user_query', content: 'hi', runId: 'run-legacy', createdAt: '2026-12-09T11:17:14Z' },
  { _id: 'b1', messageType: 'bot_response', content: 'Hi! How can I help?', runId: 'run-legacy', createdAt: '2026-12-09T11:17:20Z' },
] as ConversationMessage[];

let slotId: string;

function open(durable: boolean | undefined): void {
  slotId = useChatStore.getState().createSlot(SESSION);
  useChatStore.setState({ activeSlotId: slotId });
  const { messages } = loadHistoricalMessages(rows);
  useChatStore.getState().updateSlot(slotId, {
    threadAgentId: AGENT,
    isOwner: true,
    messages,
    ...(durable !== undefined ? { durable } : {}),
  });
}

const slot = () => useChatStore.getState().slots[slotId];

beforeEach(() => {
  resetRunAgentVersions();
  api.get.mockReset();
});

afterEach(() => {
  useChatStore.setState({ ...initialState, slots: {}, activeSlotId: null });
});

describe("an answer today's loop wrote is not a harness run", () => {
  it('its saved run id gives no run handle, so nothing asks the harness for it', () => {
    open(false);
    expect(renderHook(() => useMessageRun('run-legacy', true, { answer: true })).result.current).toBeNull();
    expect(renderHook(() => useMessageRun('run-legacy', true, { ownTurn: true, answer: true })).result.current).toBeNull();
    expect(activityRun(slot())).toBeNull();
  });

  it('nor before the server has said which harness the chat is on', () => {
    open(undefined);
    expect(renderHook(() => useMessageRun('run-legacy', true, { answer: true })).result.current).toBeNull();
    expect(activityRun(slot())).toBeNull();
  });

  it("keeps the chat on today's loop: its next turn does not ask for the harness", () => {
    open(false);
    expect(conversationHarness(slot())).toBe('legacy');
  });

  it('in a chat on the harness, the saved run is the harness run it names', () => {
    open(true);
    const handle = { agentId: AGENT, sessionId: SESSION, runId: 'run-legacy' };
    expect(renderHook(() => useMessageRun('run-legacy', true, { answer: true })).result.current).toEqual(handle);
    expect(activityRun(slot())).toEqual(handle);
    expect(conversationHarness(slot())).toBe('durable');
  });

  it('a run this tab followed live stays its answer’s run before the chat is reloaded', () => {
    open(undefined);
    useChatStore.getState().updateSlot(slotId, { lastDurableRun: { agentId: AGENT, sessionId: SESSION, runId: 'run-live' } });
    const handle = { agentId: AGENT, sessionId: SESSION, runId: 'run-live' };
    expect(renderHook(() => useMessageRun('run-live', true, { answer: true })).result.current).toEqual(handle);
    expect(renderHook(() => useMessageRun(undefined, true, { answer: true })).result.current).toEqual(handle);
    // An older answer of the chat that names another run is not given the followed one.
    expect(renderHook(() => useMessageRun('run-legacy', false, { answer: true })).result.current).toBeNull();
  });

  it("a job's or sub-agent's run, which only the harness starts, is its run as before", () => {
    open(undefined);
    expect(renderHook(() => useMessageRun('run-child', false)).result.current).toEqual({
      agentId: AGENT,
      sessionId: SESSION,
      runId: 'run-child',
    });
  });
});

describe('the version read of a harness run that is gone', () => {
  it('is a quiet background read: a 404 shows no toast and no label', async () => {
    api.get.mockRejectedValue(Object.assign(new Error('Agent run not found'), { statusCode: 404 }));
    const { result } = renderHook(() => useRunAgentVersion({ agentId: AGENT, sessionId: SESSION, runId: 'run-gone' }, true));
    await waitFor(() => expect(api.get).toHaveBeenCalledTimes(1));
    expect(api.get).toHaveBeenCalledWith(
      `/api/v1/agents/${AGENT}/conversations/${SESSION}/runs/run-gone`,
      { suppressErrorToast: true },
    );
    expect(result.current).toBeNull();
  });
});
