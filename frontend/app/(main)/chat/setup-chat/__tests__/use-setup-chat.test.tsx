import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { SWRConfig } from 'swr';
import '@/lib/i18n';

const who = vi.hoisted(() => ({ isAdmin: true as boolean | null }));
vi.mock('@/lib/store/user-store', () => ({
  useUserStore: (selector: (s: unknown) => unknown) => selector({ isAdmin: who.isAdmin }),
  selectIsAdmin: (s: { isAdmin: boolean | null }) => s.isAdmin,
}));
const api = vi.hoisted(() => ({ getOnboardingStatus: vi.fn(), updateOnboardingStatus: vi.fn() }));
vi.mock('@/app/(main)/onboarding/api', () => api);
const done = vi.hoisted(() => ({ ids: [] as string[] }));
vi.mock('@/app/(main)/components/setup-list/setup-status', async (importOriginal) => {
  const real = await importOriginal<typeof import('@/app/(main)/components/setup-list/setup-status')>();
  return {
    ...real,
    useSetupProgress: (isAdmin: boolean) => ({
      steps: isAdmin ? real.SETUP_STEPS.map((s) => ({ ...s, done: done.ids.includes(s.id) })) : null,
      isLoading: false,
      failed: false,
      refresh: vi.fn(),
    }),
  };
});
vi.mock('@/lib/store/setup-chat-store', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/store/setup-chat-store')>()),
  useSetupChatOrgId: () => 'org1',
}));
const toastApiFailure = vi.hoisted(() => vi.fn());
vi.mock('@/lib/api/error-toast', () => ({ toastApiFailure }));

import { useSetupChat } from '../use-setup-chat';
import { useSetupChatStore } from '@/lib/store/setup-chat-store';

const wrapper = ({ children }: { children: React.ReactNode }) => (
  <SWRConfig value={{ provider: () => new Map(), dedupingInterval: 0 }}>{children}</SWRConfig>
);
const hook = () => renderHook(() => useSetupChat(true), { wrapper });

beforeEach(() => {
  who.isAdmin = true;
  done.ids = [];
  api.getOnboardingStatus.mockReset().mockResolvedValue({ status: 'notConfigured' });
  api.updateOnboardingStatus.mockReset().mockResolvedValue(undefined);
  toastApiFailure.mockReset();
  useSetupChatStore.setState({ skipped: {} });
});
afterEach(() => cleanup());

describe('useSetupChat', () => {
  it('shows for an admin of a workspace not yet set up', async () => {
    const { result } = hook();
    await waitFor(() => expect(result.current.visible).toBe(true));
    expect(result.current.current).toBe('model');
  });

  it.each([false, null])('never shows for a member or an unknown role (%s), nor asks the server', async (isAdmin) => {
    who.isAdmin = isAdmin;
    const { result } = hook();
    await new Promise((r) => setTimeout(r, 10));
    expect(result.current.visible).toBe(false);
    expect(api.getOnboardingStatus).not.toHaveBeenCalled();
  });

  it.each(['configured', 'skipped'])('stays away once onboarding is %s', async (status) => {
    api.getOnboardingStatus.mockResolvedValue({ status });
    const { result } = hook();
    await waitFor(() => expect(api.getOnboardingStatus).toHaveBeenCalled());
    await new Promise((r) => setTimeout(r, 10));
    expect(result.current.visible).toBe(false);
  });

  it('stays away when every step is already done, and marks onboarding configured', async () => {
    done.ids = ['model', 'embeddings', 'storage', 'app', 'mail', 'invite'];
    const { result } = hook();
    await waitFor(() => expect(api.updateOnboardingStatus).toHaveBeenCalledWith('configured'));
    expect(result.current.visible).toBe(false);
  });

  it('stays away once it marked onboarding configured, even if a step later reads not done', async () => {
    done.ids = ['model', 'embeddings', 'storage', 'app', 'mail', 'invite'];
    const { result, rerender } = hook();
    await waitFor(() => expect(api.updateOnboardingStatus).toHaveBeenCalledWith('configured'));
    await act(async () => {});
    done.ids = ['model'];
    rerender();
    expect(result.current.visible).toBe(false);
  });

  it('closing it marks onboarding skipped', async () => {
    const { result } = hook();
    await waitFor(() => expect(result.current.visible).toBe(true));
    await act(() => result.current.close());
    expect(api.updateOnboardingStatus).toHaveBeenCalledWith('skipped');
    expect(result.current.visible).toBe(false);
  });

  it('comes back, with a toast, when closing fails', async () => {
    api.updateOnboardingStatus.mockRejectedValue(new Error('down'));
    const { result } = hook();
    await waitFor(() => expect(result.current.visible).toBe(true));
    await act(() => result.current.close());
    expect(toastApiFailure).toHaveBeenCalled();
    expect(result.current.visible).toBe(true);
  });

  it('says its last line when the last open step is put off, and marks onboarding configured', async () => {
    done.ids = ['model', 'embeddings', 'storage', 'app', 'mail'];
    const { result } = hook();
    await waitFor(() => expect(result.current.current).toBe('invite'));
    act(() => result.current.skip('invite'));
    await waitFor(() => expect(api.updateOnboardingStatus).toHaveBeenCalledWith('configured'));
    expect(result.current.visible).toBe(true);
    expect(result.current.lines.at(-1)?.id).toBe('end');
  });
});
