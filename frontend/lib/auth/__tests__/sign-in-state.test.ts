import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { rememberSignInState, takeSignInState } from '../sign-in-state';

describe('sign-in state', () => {
  beforeEach(() => {
    localStorage.clear();
    vi.useFakeTimers();
  });
  afterEach(() => vi.useRealTimers());

  it('is good once, for its own provider and its own value', () => {
    rememberSignInState('google', 'a');
    expect(takeSignInState('microsoft', 'a')).toBe(false);
    expect(takeSignInState('google', 'b')).toBe(false);
    expect(takeSignInState('google', null)).toBe(false);
    expect(takeSignInState('google', '')).toBe(false);
    expect(takeSignInState('google', 'a')).toBe(true);
    expect(takeSignInState('google', 'a')).toBe(false);
  });

  it('left behind by an abandoned sign-in, is removed by a start a day later; other keys stay', () => {
    localStorage.setItem('theme', 'dark');
    rememberSignInState('google', 'abandoned');
    vi.advanceTimersByTime(23 * 60 * 60 * 1000);
    rememberSignInState('google', 'recent');
    vi.advanceTimersByTime(2 * 60 * 60 * 1000);
    rememberSignInState('google', 'now');
    expect(takeSignInState('google', 'abandoned')).toBe(false);
    expect(takeSignInState('google', 'recent')).toBe(true);
    expect(localStorage.getItem('theme')).toBe('dark');
  });
});
