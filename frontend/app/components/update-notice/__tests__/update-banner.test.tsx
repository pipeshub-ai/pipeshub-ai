import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { SWRConfig } from 'swr';
import '@/lib/__tests__/test-i18n';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('next/link', () => ({
  default: ({ href, children }: { href: string; children: React.ReactNode }) => <a href={href}>{children}</a>,
}));

const viewer = vi.hoisted(() => ({ isAdmin: null as boolean | null }));
vi.mock('@/lib/store/user-store', () => ({
  useUserStore: (selector: (s: typeof viewer) => unknown) => selector(viewer),
  selectIsAdmin: (s: typeof viewer) => s.isAdmin,
}));

const api = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock('@/lib/api', () => ({ apiClient: api }));

import { UpdateBanner, upgradeCommand, type UpdateStatus } from '../update-banner';

const status = (over: Partial<UpdateStatus> = {}): UpdateStatus => ({
  enabled: true,
  current: '1.3.0',
  latest: {
    version: '1.4.0',
    name: '1.4.0',
    url: 'https://github.com/pipeshub-ai/pipeshub-ai/releases/tag/v1.4.0',
    publishedAt: '2026-12-01T10:00:00Z',
  },
  updateAvailable: true,
  checkedAt: '2026-12-18T00:00:00Z',
  upgradeTag: '1.4.0',
  ...over,
});

const show = () =>
  render(
    <SWRConfig value={{ provider: () => new Map() }}>
      <Theme>
        <UpdateBanner />
      </Theme>
    </SWRConfig>,
  );

beforeEach(() => {
  window.localStorage.clear();
  api.get.mockReset();
  viewer.isAdmin = true;
});
afterEach(() => cleanup());

describe('UpdateBanner', () => {
  it('tells an admin a newer release is out, with what is new and the plans', async () => {
    api.get.mockResolvedValue({ data: status() });
    show();
    expect(await screen.findByText(/PipesHub 1\.4\.0 is available\. You're on 1\.3\.0\./)).toBeTruthy();
    expect(screen.getByRole('link', { name: "What's new" }).getAttribute('href')).toBe(
      'https://github.com/pipeshub-ai/pipeshub-ai/releases/tag/v1.4.0',
    );
    expect(screen.getByRole('link', { name: 'Compare plans' }).getAttribute('href')).toBe('/workspace/license/');
    expect(api.get).toHaveBeenCalledWith('/api/v1/health/updates', { suppressErrorToast: true });
  });

  it('shows the upgrade command for the new version on request', async () => {
    api.get.mockResolvedValue({ data: status() });
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'How to upgrade' }));
    expect(screen.getByTestId('update-command').textContent).toBe('./install.sh --upgrade --version 1.4.0');
    expect(upgradeCommand('2.0.0')).toBe('./install.sh --upgrade --version 2.0.0');
  });

  it('gives a slim install the slim tag', async () => {
    api.get.mockResolvedValue({ data: status({ upgradeTag: '1.4.0-slim' }) });
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'How to upgrade' }));
    expect(screen.getByTestId('update-command').textContent).toBe('./install.sh --upgrade --version 1.4.0-slim');
  });

  it('stays hidden for that version once dismissed, and comes back for the next one', async () => {
    api.get.mockResolvedValue({ data: status() });
    show();
    fireEvent.click(await screen.findByRole('button', { name: 'Dismiss' }));
    expect(screen.queryByTestId('update-banner')).toBeNull();
    expect(window.localStorage.getItem('pipeshub.update.dismissedVersion')).toBe('1.4.0');

    cleanup();
    api.get.mockResolvedValue({ data: status({ latest: { ...status().latest!, version: '1.5.0' } }) });
    show();
    expect(await screen.findByTestId('update-banner')).toBeTruthy();
  });

  it('asks nothing and shows nothing to a member', async () => {
    viewer.isAdmin = false;
    show();
    await new Promise((r) => setTimeout(r, 20));
    expect(api.get).not.toHaveBeenCalled();
    expect(screen.queryByTestId('update-banner')).toBeNull();
  });

  it('shows nothing when up to date, when the check is off, or when the request fails', async () => {
    for (const answer of [
      () => api.get.mockResolvedValue({ data: status({ updateAvailable: false }) }),
      () => api.get.mockResolvedValue({ data: status({ enabled: false, latest: null, updateAvailable: false }) }),
      () => api.get.mockRejectedValue(new Error('403')),
    ]) {
      answer();
      show();
      await waitFor(() => expect(api.get).toHaveBeenCalled());
      await new Promise((r) => setTimeout(r, 20));
      expect(screen.queryByTestId('update-banner')).toBeNull();
      cleanup();
      api.get.mockReset();
    }
  });
});
