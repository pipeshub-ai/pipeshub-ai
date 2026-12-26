/**
 * The AI mode status is a cached read in the model-config namespace: a model write (adding one
 * marked local, say) refetches it, so a card blocked for want of a local LLM becomes choosable
 * without a reload.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, renderHook } from '@testing-library/react';

// The real AIModelsApi and AiModeApi run; only the HTTP calls are stubbed.
const http = vi.hoisted(() => ({ getMode: vi.fn(), post: vi.fn() }));
vi.mock('@/lib/api', () => ({
  apiClient: {
    get: async (url: string) => {
      if (!url.endsWith('/ai-mode')) throw new Error(`unexpected GET ${url}`);
      return { data: await http.getMode() };
    },
    post: async () => ({ data: await http.post() }),
  },
}));

import { AIModelsApi } from '../api';
import { useAiMode } from '../hooks/use-ai-mode';
import { clearSessionCache } from '@/lib/api/session-cache';

const statusWithCpu = (state: string, reasons: string[] = []) => ({
  stored: null,
  effective: { mode: 'cloud', source: 'default', degraded: false, clampedFrom: null },
  deploymentFloor: null,
  privateModesAvailable: true,
  contractVersion: 1,
  cards: { cloud: { state: 'current', reasons: [] }, cpu: { state, reasons } },
  custom: false,
});

async function settle(ms = 20) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

describe('useAiMode', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.clearAllMocks();
    clearSessionCache();
    http.post.mockResolvedValue({});
  });
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
  });

  it('reads the status again when a model is added, so the blocked card becomes available', async () => {
    http.getMode.mockResolvedValueOnce(statusWithCpu('blocked', ['NO_LOCAL_LLM'])).mockResolvedValue(statusWithCpu('available'));
    const { result } = renderHook(() => useAiMode());
    await settle();
    expect(result.current.status?.cards.find((card) => card.mode === 'cpu')?.state).toBe('blocked');

    await act(async () => {
      await AIModelsApi.addProvider({ modelType: 'llm', provider: 'openAICompatible', configuration: {}, locality: 'local' });
    });
    await settle();

    expect(http.getMode).toHaveBeenCalledTimes(2);
    expect(result.current.status?.cards.find((card) => card.mode === 'cpu')?.state).toBe('available');
  });

  it('keeps a failed read apart from a status: nothing shown as chosen, and a retry reads again', async () => {
    http.getMode.mockRejectedValueOnce(new Error('down')).mockResolvedValue(statusWithCpu('available'));
    const { result } = renderHook(() => useAiMode());
    await settle();
    expect(result.current.status).toBeNull();
    expect(result.current.error).toBeTruthy();

    await act(async () => {
      await result.current.reload();
    });
    expect(result.current.error).toBeNull();
    expect(result.current.status?.privateModesAvailable).toBe(true);
  });

  it('does not read while disabled', async () => {
    const { result } = renderHook(() => useAiMode(false));
    await settle();
    expect(http.getMode).not.toHaveBeenCalled();
    expect(result.current).toMatchObject({ status: null, loading: false, error: null });
  });
});
