/**
 * refreshIfStale (tab focus) reads the flags at most once per window, also while the read keeps failing.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('@/lib/api/axios-instance', () => ({ apiClient: { get: vi.fn() } }));

import { apiClient } from '@/lib/api/axios-instance';

const get = vi.mocked(apiClient.get);
const MINUTE = 60_000;
const START = new Date('2026-01-01T00:00:00Z').getTime();

async function freshStore() {
  vi.resetModules();
  return (await import('../feature-flags-store')).useFeatureFlagsStore;
}

beforeEach(() => {
  // The clock is moved with setSystemTime only, so a pending retry never fires and every read counted here is a focus.
  vi.useFakeTimers();
  vi.setSystemTime(START);
  get.mockReset();
});

afterEach(() => {
  vi.useRealTimers();
});

describe('refreshIfStale', () => {
  it('does not ask again within the window after a read that answered', async () => {
    get.mockResolvedValue({ data: { featureFlags: { ENABLE_SKILLS: true } } });
    const store = await freshStore();
    await store.getState().refreshIfStale(MINUTE);
    expect(get).toHaveBeenCalledTimes(1);
    vi.setSystemTime(START + 30_000);
    await store.getState().refreshIfStale(MINUTE);
    expect(get).toHaveBeenCalledTimes(1);
    vi.setSystemTime(START + MINUTE + 1);
    await store.getState().refreshIfStale(MINUTE);
    expect(get).toHaveBeenCalledTimes(2);
  });

  it('does not ask on every focus while the read keeps failing', async () => {
    get.mockRejectedValue(new Error('down'));
    const store = await freshStore();
    await store.getState().refreshIfStale(MINUTE).catch(() => undefined);
    expect(get).toHaveBeenCalledTimes(1);
    for (const at of [5_000, 20_000, 45_000]) {
      vi.setSystemTime(START + at);
      await store.getState().refreshIfStale(MINUTE).catch(() => undefined);
    }
    expect(get).toHaveBeenCalledTimes(1);
    vi.setSystemTime(START + MINUTE + 1);
    await store.getState().refreshIfStale(MINUTE).catch(() => undefined);
    expect(get).toHaveBeenCalledTimes(2);
  });
});
