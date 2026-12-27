import { describe, expect, it } from 'vitest';
import type { SSEEvent } from '@/lib/api';
import { TrailReducer } from '@/lib/harness-jobs/durable-trail';
import { words } from '@/lib/harness-jobs/__tests__/fixtures';
import { createAGUIEventHandler } from '../agui-event-handler';
import type { StreamMessageCallbacks } from '../api';
import { approvalStreamCallbacks } from '../approvals';
import { useChatStore } from '../store';

// A sub-agent's wait comes on its parent's stream under the parent's run id, told apart only by `childRunId`:
// each source's wait stands on its own, and the slot shows their sum.
const waiting = (count: number, paused: boolean, childRunId?: string): SSEEvent =>
  ({
    event: 'CUSTOM',
    data: { type: 'CUSTOM', name: 'interaction_waiting', runId: 'run-parent', value: { count, paused, ...(childRunId ? { childRunId } : {}) } },
  }) as SSEEvent;

function chat() {
  const slot = useChatStore.getState().createSlot('ses-1');
  useChatStore.getState().updateSlot(slot, { durableRun: { agentId: 'a', sessionId: 'ses-1', runId: 'run-parent' } });
  const handle = createAGUIEventHandler(approvalStreamCallbacks(slot) as StreamMessageCallbacks);
  return { handle, shown: () => useChatStore.getState().slots[slot]?.interactionWaiting, slot };
}

describe('interaction_waiting per source', () => {
  it('two paused children sum; one clearing leaves the other', () => {
    const { handle, shown } = chat();
    handle(waiting(1, true, 'child-a'));
    handle(waiting(2, true, 'child-b'));
    expect(shown()).toEqual({ count: 3, paused: true });
    handle(waiting(0, false, 'child-a'));
    expect(shown()).toEqual({ count: 2, paused: true });
  });

  it('a child clearing leaves the run’s own wait', () => {
    const { handle, shown } = chat();
    handle(waiting(1, false));
    handle(waiting(1, true, 'child-a'));
    expect(shown()).toEqual({ count: 2, paused: true });
    handle(waiting(0, false, 'child-a'));
    expect(shown()).toEqual({ count: 1, paused: false });
  });

  it('a new run drops every source’s wait', () => {
    const { handle, shown, slot } = chat();
    handle(waiting(1, true, 'child-a'));
    useChatStore.getState().updateSlot(slot, { durableRun: { agentId: 'a', sessionId: 'ses-1', runId: 'run-2' } });
    handle(waiting(1, false));
    expect(shown()).toEqual({ count: 1, paused: false });
  });

  it('the trail still needs you while one child waits after another cleared', () => {
    const trail = new TrailReducer(words);
    trail.apply(waiting(1, true, 'child-a'));
    trail.apply(waiting(1, true, 'child-b'));
    trail.apply(waiting(0, false, 'child-a'));
    expect(trail.view().status).toBe('needsYou');
    trail.apply(waiting(0, false, 'child-b'));
    expect(trail.view().status).not.toBe('needsYou');
  });
});
