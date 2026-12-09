import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { SWRConfig, useSWRConfig } from 'swr';
import { SWR_NS } from '@/lib/api/swr-cache';
import type { LicenseStatusView } from '../types';

const getStatus = vi.hoisted(() => vi.fn());
vi.mock('../api', () => ({ LicenseApi: { getStatus } }));
vi.mock('@/lib/hooks/use-enterprise-prompt', () => ({ useEnterprisePrompt: () => true }));

import { useCurrentPlan } from '../use-current-plan';

const pro = { status: 'active', license: { type: 'pro' } } as unknown as LicenseStatusView;

// A cache of its own per test, so no answer carries over.
const wrapper = ({ children }: { children: React.ReactNode }) => (
  <SWRConfig value={{ provider: () => new Map() }}>{children}</SWRConfig>
);

const render = () => renderHook(() => ({ plan: useCurrentPlan(), swr: useSWRConfig() }), { wrapper });

afterEach(() => {
  cleanup();
  getStatus.mockReset();
});

describe('useCurrentPlan', () => {
  it('names the plan once the status is read, quietly', async () => {
    getStatus.mockResolvedValue(pro);
    const { result } = render();

    expect(result.current.plan).toBeUndefined();
    await waitFor(() => expect(result.current.plan).toBe('pro'));
    expect(getStatus).toHaveBeenCalledWith({ quiet: true });
  });

  it('names no plan when the status cannot be read', async () => {
    getStatus.mockRejectedValue(new Error('down'));
    const { result } = render();

    await waitFor(() => expect(getStatus).toHaveBeenCalled());
    expect(result.current.plan).toBeUndefined();
  });

  it('stops naming the last plan when a refresh fails, and names it again once one succeeds', async () => {
    getStatus.mockResolvedValue(pro);
    const { result } = render();
    await waitFor(() => expect(result.current.plan).toBe('pro'));

    getStatus.mockRejectedValue(new Error('down'));
    await act(() => result.current.swr.mutate([SWR_NS.licenseStatus]));
    await waitFor(() => expect(result.current.plan).toBeUndefined());

    getStatus.mockResolvedValue(pro);
    await act(() => result.current.swr.mutate([SWR_NS.licenseStatus]));
    await waitFor(() => expect(result.current.plan).toBe('pro'));
  });
});
