import React from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { act, renderHook, waitFor } from '@testing-library/react';
import { SWRConfig } from 'swr';

const api = vi.hoisted(() => ({ getConfig: vi.fn() }));
vi.mock('@/app/(main)/workspace/web-search/api', () => ({ WebSearchApi: api }));

import { useWebSearchConfigured, useWebSearchSwitchedOff } from '../use-web-search-configured';
import { pageOpens } from '@/lib/utils/page-opening';

const wrapper = ({ children }: { children: React.ReactNode }) => (
  <SWRConfig value={{ provider: () => new Map() }}>{children}</SWRConfig>
);

beforeEach(() => api.getConfig.mockReset());

describe('useWebSearchConfigured', () => {
  it('is unknown until the setting is read', async () => {
    let answer!: (value: unknown) => void;
    api.getConfig.mockReturnValue(new Promise((resolve) => { answer = resolve; }));
    const { result } = renderHook(() => useWebSearchConfigured(), { wrapper });
    expect(result.current).toBeNull();
    answer({ providers: [], configured: true });
    await waitFor(() => expect(result.current).toBe(true));
  });

  it.each([true, false])('reports what the server says (%s)', async (configured) => {
    api.getConfig.mockResolvedValue({ providers: [], configured });
    const { result } = renderHook(() => useWebSearchConfigured(), { wrapper });
    await waitFor(() => expect(result.current).toBe(configured));
  });

  it('waits while the page opens, and is read when the person turns to it: only a menu shows it', async () => {
    pageOpens();
    api.getConfig.mockResolvedValue({ providers: [], configured: false });
    const { result } = renderHook(() => useWebSearchConfigured(), { wrapper });
    await Promise.resolve();
    expect(api.getConfig).not.toHaveBeenCalled();
    act(() => void document.dispatchEvent(new Event('pointerdown')));
    await waitFor(() => expect(result.current).toBe(false));
  });

  it('reads quietly: a failed background read shows no error toast', async () => {
    api.getConfig.mockResolvedValue({ providers: [], configured: true });
    renderHook(() => useWebSearchConfigured(), { wrapper });
    await waitFor(() => expect(api.getConfig).toHaveBeenCalledWith({ suppressErrorToast: true }));
  });

  it('stays unknown when the server sends no flag, so an older server keeps web search', async () => {
    api.getConfig.mockResolvedValue({ providers: [] });
    const { result } = renderHook(() => useWebSearchConfigured(), { wrapper });
    await waitFor(() => expect(api.getConfig).toHaveBeenCalled());
    expect(result.current).toBeNull();
  });
});

describe('useWebSearchSwitchedOff', () => {
  const stored = [{ providerKey: 'k', provider: 'duckduckgo', configuration: {}, isDefault: true }];

  it.each([
    ['off with a default provider stored', { providers: stored, enabled: false }, true],
    ['off with nothing stored: it is just not set up', { providers: [], enabled: false }, false],
    ['off with providers but no default', { providers: [{ ...stored[0], isDefault: false }], enabled: false }, false],
    ['on', { providers: stored, enabled: true }, false],
  ])('%s', async (_name, config, expected) => {
    api.getConfig.mockResolvedValue(config);
    const { result } = renderHook(() => useWebSearchSwitchedOff(), { wrapper });
    await waitFor(() => expect(api.getConfig).toHaveBeenCalled());
    await waitFor(() => expect(result.current).toBe(expected));
  });
});
