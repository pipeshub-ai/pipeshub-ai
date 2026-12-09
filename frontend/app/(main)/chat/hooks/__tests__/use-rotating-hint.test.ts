import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { act, renderHook } from '@testing-library/react';
import { HINT_INTERVAL_MS, useRotatingHint } from '../use-rotating-hint';

const HINTS = ['Ask anything...', 'Type @ to search a collection or app', 'Type / to see commands'];

function mockReducedMotion(reduce: boolean) {
  const listeners: Array<() => void> = [];
  const query = {
    matches: reduce,
    addEventListener: (_: string, fn: () => void) => listeners.push(fn),
    removeEventListener: () => {},
  };
  Object.defineProperty(window, 'matchMedia', { configurable: true, value: vi.fn(() => query) });
  return {
    set(next: boolean) {
      query.matches = next;
      act(() => listeners.forEach((fn) => fn()));
    },
  };
}

function tick(times = 1) {
  act(() => {
    vi.advanceTimersByTime(HINT_INTERVAL_MS * times);
  });
}

beforeEach(() => {
  vi.useFakeTimers();
  mockReducedMotion(false);
});

afterEach(() => {
  vi.useRealTimers();
  Object.defineProperty(document, 'hidden', { configurable: true, value: false });
});

describe('useRotatingHint', () => {
  it('shows the placeholder, then each hint in turn, round and round', () => {
    const { result } = renderHook(() => useRotatingHint(HINTS, true));
    expect(result.current).toBe(HINTS[0]);
    tick();
    expect(result.current).toBe(HINTS[1]);
    tick();
    expect(result.current).toBe(HINTS[2]);
    tick();
    expect(result.current).toBe(HINTS[0]);
  });

  it('rests on the placeholder while inactive, and starts from it again', () => {
    const { result, rerender } = renderHook(({ active }) => useRotatingHint(HINTS, active), {
      initialProps: { active: true },
    });
    tick();
    expect(result.current).toBe(HINTS[1]);
    rerender({ active: false });
    expect(result.current).toBe(HINTS[0]);
    tick(3);
    expect(result.current).toBe(HINTS[0]);
    rerender({ active: true });
    expect(result.current).toBe(HINTS[0]);
    tick();
    expect(result.current).toBe(HINTS[1]);
  });

  it('starts a new list at its first hint', () => {
    const { result, rerender } = renderHook(({ hints }) => useRotatingHint(hints, true), {
      initialProps: { hints: HINTS },
    });
    tick();
    expect(result.current).toBe(HINTS[1]);
    const other = ['Message the chat, or @PipesHub to ask', 'Type @ to notify a teammate'];
    rerender({ hints: other });
    expect(result.current).toBe(other[0]);
    tick();
    expect(result.current).toBe(other[1]);
  });

  it('keeps the same list given anew (same words) where it was', () => {
    const { result, rerender } = renderHook(({ hints }) => useRotatingHint(hints, true), {
      initialProps: { hints: [...HINTS] },
    });
    tick();
    rerender({ hints: [...HINTS] });
    expect(result.current).toBe(HINTS[1]);
  });

  it('never moves under reduced motion, and stops when it is turned on', () => {
    const motion = mockReducedMotion(true);
    const { result } = renderHook(() => useRotatingHint(HINTS, true));
    tick(2);
    expect(result.current).toBe(HINTS[0]);
    motion.set(false);
    tick();
    expect(result.current).toBe(HINTS[1]);
    motion.set(true);
    expect(result.current).toBe(HINTS[0]);
  });

  it('pauses on the placeholder while the tab is hidden', () => {
    const { result } = renderHook(() => useRotatingHint(HINTS, true));
    act(() => {
      Object.defineProperty(document, 'hidden', { configurable: true, value: true });
      document.dispatchEvent(new Event('visibilitychange'));
    });
    tick(2);
    expect(result.current).toBe(HINTS[0]);
  });

  it('a single hint, or none, never moves', () => {
    expect(renderHook(() => useRotatingHint(['Only'], true)).result.current).toBe('Only');
    expect(renderHook(() => useRotatingHint([], true)).result.current).toBe('');
  });
});
