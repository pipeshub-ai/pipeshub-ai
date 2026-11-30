/**
 * ADR-MEM-03 D2: what a turn kept is read by the run's actor, in anyone's conversation (TurnMemoriesController checks
 * the actor). A collaborator whose own send started the turn in someone else's conversation gets its handle. A run
 * the tab only follows (a viewer watching the owner's live run, CJ-5) gets none: that read would be refused. The
 * activity reads stay the owner's (D-5).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { renderHook } from '@testing-library/react';

vi.mock('@/lib/api', () => ({ apiClient: { get: vi.fn(), post: vi.fn(), put: vi.fn() }, streamSSEGet: vi.fn() }));

const { useChatStore } = await import('../store');
const { useMessageRun } = await import('../components/activity-panel/use-activity-run');

const initialState = useChatStore.getState();
let slotId: string;

describe('ADR-MEM-03 D2: the turn memories handle', () => {
  beforeEach(() => {
    slotId = useChatStore.getState().createSlot('ses-shared');
    useChatStore.setState({ activeSlotId: slotId });
    useChatStore.getState().updateSlot(slotId, {
      isOwner: false,
      lastDurableRun: { sessionId: 'ses-shared', runId: 'run-1' },
    });
  });
  afterEach(() => {
    useChatStore.setState({ ...initialState, slots: {}, activeSlotId: null });
  });

  it("a collaborator's own send in someone else's conversation has a handle for what its turn kept", () => {
    useChatStore.getState().updateSlot(slotId, { sentRunId: 'run-1' });
    const own = renderHook(() => useMessageRun(undefined, true, { ownTurn: true }));
    expect(own.result.current).toEqual({ sessionId: 'ses-shared', runId: 'run-1' });
    const named = renderHook(() => useMessageRun('run-1', true, { ownTurn: true }));
    expect(named.result.current).toEqual({ sessionId: 'ses-shared', runId: 'run-1' });
  });

  it("a viewer following the owner's live run gets none, nor a run named by its message", () => {
    expect(renderHook(() => useMessageRun(undefined, true, { ownTurn: true })).result.current).toBeNull();
    expect(renderHook(() => useMessageRun('run-1', true, { ownTurn: true })).result.current).toBeNull();
  });

  it('the activity reads stay the owner’s even for a run this tab sent', () => {
    useChatStore.getState().updateSlot(slotId, { sentRunId: 'run-1' });
    expect(renderHook(() => useMessageRun(undefined, true)).result.current).toBeNull();
  });
});
