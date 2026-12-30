import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, renderHook } from '@testing-library/react';
import { usePollWhile } from '../use-poll-while';

let hidden = false;
const show = (visible: boolean) =>
  act(async () => {
    hidden = !visible;
    document.dispatchEvent(new Event('visibilitychange'));
  });
const pass = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));

beforeEach(() => {
  hidden = false;
  vi.spyOn(document, 'hidden', 'get').mockImplementation(() => hidden);
  vi.useFakeTimers();
});
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe('usePollWhile', () => {
  it('reads again while active, more slowly each time, and stops when done', async () => {
    const refresh = vi.fn(async () => {});
    const { rerender } = renderHook(({ active }) => usePollWhile(active, refresh), { initialProps: { active: true } });
    expect(refresh).not.toHaveBeenCalled();
    await pass(3_000);
    expect(refresh).toHaveBeenCalledTimes(1);
    await pass(3_000);
    expect(refresh).toHaveBeenCalledTimes(1);
    await pass(1_500);
    expect(refresh).toHaveBeenCalledTimes(2);
    await pass(10 * 60_000);
    const slowed = refresh.mock.calls.length;
    await pass(20_000);
    expect(refresh).toHaveBeenCalledTimes(slowed + 1);

    rerender({ active: false });
    await pass(60_000);
    expect(refresh).toHaveBeenCalledTimes(slowed + 1);
  });

  it('does not read while the page is hidden, and reads at once when it is shown again', async () => {
    const refresh = vi.fn(async () => {});
    renderHook(() => usePollWhile(true, refresh));
    await show(false);
    await pass(60_000);
    expect(refresh).not.toHaveBeenCalled();
    await show(true);
    expect(refresh).toHaveBeenCalledTimes(1);
    await pass(4_500);
    expect(refresh).toHaveBeenCalledTimes(2);
  });

  it('goes on after a failed read and never runs two at once', async () => {
    let finish: () => void = () => {};
    const refresh = vi
      .fn<() => Promise<void>>()
      .mockRejectedValueOnce(new Error('offline'))
      .mockImplementationOnce(() => new Promise((resolve) => (finish = resolve)))
      .mockResolvedValue(undefined);
    renderHook(() => usePollWhile(true, refresh));
    await pass(3_000);
    await pass(4_500);
    expect(refresh).toHaveBeenCalledTimes(2);
    await show(false);
    await show(true);
    await pass(60_000);
    expect(refresh).toHaveBeenCalledTimes(2);
    await act(async () => finish());
    await pass(20_000);
    expect(refresh.mock.calls.length).toBeGreaterThan(2);
  });

  it('reads for a moment after a request, before anything is queued', async () => {
    const refresh = vi.fn(async () => {});
    const { result } = renderHook(() => usePollWhile(false, refresh));
    await pass(60_000);
    expect(refresh).not.toHaveBeenCalled();
    act(() => result.current());
    await pass(3_000);
    expect(refresh).toHaveBeenCalledTimes(1);
    await pass(60_000);
    const last = refresh.mock.calls.length;
    await pass(60_000);
    expect(refresh).toHaveBeenCalledTimes(last);
  });
});
