/** ADR-MEM-03 D2: a finished turn's memories, read again while the run's ending settles them. */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, renderHook } from '@testing-library/react';

const api = vi.hoisted(() => ({ getRunMemories: vi.fn() }));
vi.mock('../../api', () => ({ ChatApi: api }));

import { TURN_MEMORIES_READS, TURN_MEMORIES_RETRY_MS, useTurnMemories } from '../use-turn-memories';

const RUN = { sessionId: 's1', runId: 'r1' };
const flush = async (): Promise<void> => {
  await act(async () => {
    await Promise.resolve();
  });
};

beforeEach(() => {
  vi.useFakeTimers();
  api.getRunMemories.mockReset();
});
afterEach(() => vi.useRealTimers());

describe('useTurnMemories', () => {
  it('reads nothing while disabled or without a run', async () => {
    renderHook(() => useTurnMemories(RUN, false));
    renderHook(() => useTurnMemories(null, true));
    await flush();
    expect(api.getRunMemories).not.toHaveBeenCalled();
  });

  it('answers what Node counted, null before it has', async () => {
    api.getRunMemories.mockResolvedValue({ saved: 1, waiting: 0, settling: 0 });
    const { result } = renderHook(() => useTurnMemories(RUN, true));
    expect(result.current).toBeNull();
    await flush();
    expect(result.current).toEqual({ saved: 1, waiting: 0, settling: 0 });
    expect(api.getRunMemories).toHaveBeenCalledTimes(1);
    expect(api.getRunMemories.mock.calls[0]?.[0]).toEqual(RUN);
  });

  it('reads again while proposals are settling, a bounded number of times', async () => {
    api.getRunMemories.mockResolvedValue({ saved: 0, waiting: 0, settling: 1 });
    renderHook(() => useTurnMemories(RUN, true));
    for (let i = 0; i < TURN_MEMORIES_READS + 2; i += 1) {
      await flush();
      await act(async () => {
        vi.advanceTimersByTime(TURN_MEMORIES_RETRY_MS);
      });
    }
    expect(api.getRunMemories).toHaveBeenCalledTimes(TURN_MEMORIES_READS);
  });

  it('stops once settled, and a failure leaves it null', async () => {
    api.getRunMemories
      .mockResolvedValueOnce({ saved: 0, waiting: 0, settling: 2 })
      .mockResolvedValueOnce({ saved: 0, waiting: 2, settling: 0 });
    const { result } = renderHook(() => useTurnMemories(RUN, true));
    await flush();
    await act(async () => {
      vi.advanceTimersByTime(TURN_MEMORIES_RETRY_MS);
    });
    await flush();
    expect(result.current).toEqual({ saved: 0, waiting: 2, settling: 0 });
    await act(async () => {
      vi.advanceTimersByTime(TURN_MEMORIES_RETRY_MS * 3);
    });
    expect(api.getRunMemories).toHaveBeenCalledTimes(2);
    api.getRunMemories.mockRejectedValue(new Error('down'));
    const failed = renderHook(() => useTurnMemories({ ...RUN, runId: 'r2' }, true));
    await flush();
    expect(failed.result.current).toBeNull();
  });
});
