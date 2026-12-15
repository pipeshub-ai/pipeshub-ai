import { act, renderHook } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { useLingeringValue } from '../use-lingering-value';

afterEach(() => {
  vi.useRealTimers();
});

describe('useLingeringValue', () => {
  it('keeps the last value, closed, until the close animation has run', () => {
    vi.useFakeTimers();
    const item = { name: 'Q3 plan' };
    const { result, rerender } = renderHook(({ value }) => useLingeringValue(value, 200), {
      initialProps: { value: item as typeof item | null },
    });
    expect(result.current).toEqual({ value: item, open: true });

    rerender({ value: null });
    expect(result.current).toEqual({ value: item, open: false });

    act(() => vi.advanceTimersByTime(200));
    expect(result.current).toEqual({ value: null, open: false });
  });

  it('opens again at once with a new value while the last one is still closing', () => {
    vi.useFakeTimers();
    const first = { name: 'first' };
    const second = { name: 'second' };
    const { result, rerender } = renderHook(({ value }) => useLingeringValue(value, 200), {
      initialProps: { value: first as typeof first | null },
    });
    rerender({ value: null });
    rerender({ value: second });
    expect(result.current).toEqual({ value: second, open: true });

    act(() => vi.advanceTimersByTime(500));
    expect(result.current).toEqual({ value: second, open: true });
  });
});
