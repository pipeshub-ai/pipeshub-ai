/**
 * ADR-MEM-03 D2: what a turn kept is read by the run's actor, in anyone's conversation (TurnMemoriesController checks
 * the actor). A collaborator who started the turn in someone else's conversation gets its handle; the activity reads,
 * which are the owner's alone (D-5), and a run the tab did not start, do not.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { renderHook } from '@testing-library/react';

vi.mock('@/lib/api', () => ({ apiClient: { get: vi.fn(), post: vi.fn(), put: vi.fn() }, streamSSEGet: vi.fn() }));

const { useChatStore } = await import('../store');
const { useMessageRun } = await import('../components/activity-panel/use-activity-run');

const initialState = useChatStore.getState();

describe('ADR-MEM-03 D2: the turn memories handle', () => {
  beforeEach(() => {
    const slotId = useChatStore.getState().createSlot('ses-shared');
    useChatStore.setState({ activeSlotId: slotId });
    useChatStore.getState().updateSlot(slotId, {
      isOwner: false,
      lastDurableRun: { sessionId: 'ses-shared', runId: 'run-mine' },
    });
  });
  afterEach(() => {
    useChatStore.setState({ ...initialState, slots: {}, activeSlotId: null });
  });

  it("a collaborator's own turn in someone else's conversation has a handle for what it kept", () => {
    const own = renderHook(() => useMessageRun(undefined, true, { ownTurn: true }));
    expect(own.result.current).toEqual({ sessionId: 'ses-shared', runId: 'run-mine' });
    const named = renderHook(() => useMessageRun('run-mine', true, { ownTurn: true }));
    expect(named.result.current).toEqual({ sessionId: 'ses-shared', runId: 'run-mine' });
  });

  it('the activity reads stay the owner’s, and a run this tab did not start gets none', () => {
    expect(renderHook(() => useMessageRun(undefined, true)).result.current).toBeNull();
    expect(renderHook(() => useMessageRun('run-theirs', true, { ownTurn: true })).result.current).toBeNull();
  });
});
