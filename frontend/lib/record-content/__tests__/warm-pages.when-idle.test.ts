/**
 * whenIdle, the scheduler warmPages uses by default: a 200 ms pause, then the browser's idle callback (2 s timeout)
 * or, where there is none, nothing more. An abort settles it at once and leaves no timer or idle callback behind.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { whenIdle } from '../warm-pages';

function track(p: Promise<void>) {
  const state = { done: false };
  void p.then(() => {
    state.done = true;
  });
  return state;
}

/** A stand-in for requestIdleCallback that runs its callbacks only when the test says so. */
function stubIdle() {
  const callbacks = new Map<number, () => void>();
  let next = 1;
  const request = vi.fn((cb: () => void, _opts?: { timeout: number }) => {
    callbacks.set(next, cb);
    return next++;
  });
  const cancel = vi.fn((id: number) => {
    callbacks.delete(id);
  });
  vi.stubGlobal('requestIdleCallback', request);
  vi.stubGlobal('cancelIdleCallback', cancel);
  return { request, cancel, callbacks, runAll: () => [...callbacks.values()].forEach((cb) => cb()) };
}

beforeEach(() => {
  vi.useFakeTimers();
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe('whenIdle', () => {
  it('without requestIdleCallback, resolves after 200 ms', async () => {
    vi.stubGlobal('requestIdleCallback', undefined);
    const state = track(whenIdle(new AbortController().signal));
    await vi.advanceTimersByTimeAsync(199);
    expect(state.done).toBe(false);
    await vi.advanceTimersByTimeAsync(1);
    expect(state.done).toBe(true);
  });

  it('with requestIdleCallback, waits 200 ms and then for the idle callback, with a 2 s timeout', async () => {
    const idle = stubIdle();
    const state = track(whenIdle(new AbortController().signal));
    await vi.advanceTimersByTimeAsync(199);
    expect(idle.request).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    expect(idle.request).toHaveBeenCalledTimes(1);
    expect(idle.request.mock.calls[0][1]).toEqual({ timeout: 2000 });
    await vi.advanceTimersByTimeAsync(5000);
    expect(state.done).toBe(false);
    idle.runAll();
    await vi.advanceTimersByTimeAsync(0);
    expect(state.done).toBe(true);
  });

  it('an abort during the pause resolves at once and cancels the timer', async () => {
    const idle = stubIdle();
    const controller = new AbortController();
    const state = track(whenIdle(controller.signal));
    controller.abort();
    await vi.advanceTimersByTimeAsync(0);
    expect(state.done).toBe(true);
    expect(vi.getTimerCount()).toBe(0);
    await vi.advanceTimersByTimeAsync(1000);
    expect(idle.request).not.toHaveBeenCalled();
  });

  it('an abort while waiting for the idle callback resolves at once and cancels the callback', async () => {
    const idle = stubIdle();
    const controller = new AbortController();
    const state = track(whenIdle(controller.signal));
    await vi.advanceTimersByTimeAsync(200);
    expect(idle.callbacks.size).toBe(1);
    controller.abort();
    await vi.advanceTimersByTimeAsync(0);
    expect(state.done).toBe(true);
    expect(idle.cancel).toHaveBeenCalledWith(1);
    expect(idle.callbacks.size).toBe(0);
  });

  it('an already aborted signal resolves at once and schedules nothing', async () => {
    const idle = stubIdle();
    const controller = new AbortController();
    controller.abort();
    const state = track(whenIdle(controller.signal));
    await vi.advanceTimersByTimeAsync(0);
    expect(state.done).toBe(true);
    expect(vi.getTimerCount()).toBe(0);
    expect(idle.request).not.toHaveBeenCalled();
  });
});
