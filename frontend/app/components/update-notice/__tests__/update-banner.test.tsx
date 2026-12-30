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

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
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
  api.post.mockReset();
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

  describe('Upgrade now', () => {
    const ready = { available: true, requested: false, report: null };

    it('is offered only where the host helper is set up', async () => {
      api.get.mockResolvedValue({ data: status() });
      show();
      await screen.findByTestId('update-banner');
      expect(screen.queryByRole('button', { name: 'Upgrade now' })).toBeNull();
      cleanup();
      api.get.mockResolvedValue({ data: status({ oneClick: ready }) });
      show();
      expect(await screen.findByRole('button', { name: 'Upgrade now' })).toBeTruthy();
    });

    it('asks first, then requests exactly the offered release', async () => {
      api.get.mockResolvedValue({ data: status({ oneClick: ready }) });
      api.post.mockResolvedValue({ data: { requested: '1.4.0' } });
      show();
      fireEvent.click(await screen.findByRole('button', { name: 'Upgrade now' }));
      expect(screen.getByText(/unavailable for a few minutes/)).toBeTruthy();
      expect(api.post).not.toHaveBeenCalled();
      fireEvent.click(screen.getByRole('button', { name: 'Upgrade to 1.4.0' }));
      await waitFor(() =>
        expect(api.post).toHaveBeenCalledWith('/api/v1/health/updates/upgrade', { version: '1.4.0' }, { suppressErrorToast: true }),
      );
    });

    it('can be cancelled without requesting anything', async () => {
      api.get.mockResolvedValue({ data: status({ oneClick: ready }) });
      show();
      fireEvent.click(await screen.findByRole('button', { name: 'Upgrade now' }));
      fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
      expect(screen.getByRole('button', { name: 'Upgrade now' })).toBeTruthy();
      expect(api.post).not.toHaveBeenCalled();
    });

    it('follows a requested, running, failed or refused upgrade of that release', async () => {
      const cases: [NonNullable<UpdateStatus['oneClick']>, RegExp, boolean][] = [
        [{ ...ready, requested: true }, /Upgrade to 1\.4\.0 requested/, false],
        [{ ...ready, report: { state: 'running', version: '1.4.0' } }, /Upgrading to 1\.4\.0/, false],
        // The helper has taken the request and not read its release yet: still that upgrade, not a new offer.
        [{ ...ready, report: { state: 'running', version: '' } }, /Upgrading to 1\.4\.0/, false],
        [{ ...ready, report: { state: 'failed', version: '1.4.0' } }, /nothing was rolled back/, true],
        [{ ...ready, report: { state: 'refused', version: '1.4.0' } }, /refused the upgrade to 1\.4\.0/, true],
      ];
      for (const [oneClick, text, canRetry] of cases) {
        api.get.mockResolvedValue({ data: status({ oneClick }) });
        show();
        expect(await screen.findByText(text)).toBeTruthy();
        expect(screen.queryByRole('button', { name: 'Upgrade now' }) !== null).toBe(canRetry);
        cleanup();
      }
    });

    it('keeps asking through the restart while an upgrade runs', async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        api.get
          .mockResolvedValueOnce({ data: status({ oneClick: { ...ready, report: { state: 'running', version: '1.4.0' } } }) })
          .mockRejectedValueOnce(new Error('restarting'))
          .mockResolvedValue({ data: status({ oneClick: { ...ready, report: { state: 'failed', version: '1.4.0' } } }) });
        show();
        expect(await screen.findByText(/Upgrading to 1\.4\.0/)).toBeTruthy();
        await vi.advanceTimersByTimeAsync(10_000);
        expect(api.get).toHaveBeenCalledTimes(2);
        await vi.advanceTimersByTimeAsync(10_000);
        expect(await screen.findByText(/nothing was rolled back/)).toBeTruthy();
        expect(api.get).toHaveBeenCalledTimes(3);
      } finally {
        vi.useRealTimers();
      }
    });

    it('offers no second request while the first is on its way', async () => {
      api.get.mockResolvedValue({ data: status({ oneClick: ready }) });
      let land: (v: unknown) => void = () => {};
      api.post.mockReturnValue(new Promise((resolve) => { land = resolve; }));
      show();
      fireEvent.click(await screen.findByRole('button', { name: 'Upgrade now' }));
      fireEvent.click(screen.getByRole('button', { name: 'Upgrade to 1.4.0' }));
      await waitFor(() => expect(api.post).toHaveBeenCalledTimes(1));
      expect(screen.queryByRole('button', { name: 'Upgrade now' })).toBeNull();
      api.get.mockResolvedValue({ data: status({ oneClick: { ...ready, requested: true } }) });
      land({ data: { requested: '1.4.0' } });
      expect(await screen.findByText(/Upgrade to 1\.4\.0 requested/)).toBeTruthy();
      expect(screen.queryByRole('button', { name: 'Upgrade now' })).toBeNull();
      expect(api.post).toHaveBeenCalledTimes(1);
    });

    it('follows an accepted request even when the next status read fails', async () => {
      api.get.mockResolvedValueOnce({ data: status({ oneClick: ready }) }).mockRejectedValue(new Error('restarting'));
      api.post.mockResolvedValue({ data: { requested: '1.4.0' } });
      show();
      fireEvent.click(await screen.findByRole('button', { name: 'Upgrade now' }));
      fireEvent.click(screen.getByRole('button', { name: 'Upgrade to 1.4.0' }));
      expect(await screen.findByText(/Upgrade to 1\.4\.0 requested/)).toBeTruthy();
      await waitFor(() => expect(api.get).toHaveBeenCalledTimes(2));
      expect(screen.queryByRole('button', { name: 'Upgrade now' })).toBeNull();
    });

    it('says how the upgrade ended once the new release runs and nothing is on offer', async () => {
      const done = (report: NonNullable<UpdateStatus['oneClick']>['report']) =>
        status({ current: '1.4.0', updateAvailable: false, oneClick: { ...ready, report } });
      api.get.mockResolvedValue({ data: done({ state: 'failed', version: '1.4.0' }) });
      show();
      expect(await screen.findByText(/upgrade to 1\.4\.0 failed/)).toBeTruthy();
      cleanup();
      api.get.mockResolvedValue({ data: done({ state: 'running', version: '1.4.0' }) });
      show();
      expect(await screen.findByText(/Upgrading to 1\.4\.0/)).toBeTruthy();
      cleanup();
      api.get.mockResolvedValue({ data: done({ state: 'succeeded', version: '1.4.0' }) });
      show();
      await waitFor(() => expect(api.get).toHaveBeenCalled());
      expect(screen.queryByTestId('update-banner')).toBeNull();
    });

    it('follows a running upgrade even after a newer release is offered', async () => {
      api.get.mockResolvedValue({ data: status({ oneClick: { ...ready, report: { state: 'running', version: '1.3.5' } } }) });
      show();
      expect(await screen.findByText(/Upgrading to 1\.3\.5/)).toBeTruthy();
    });

    it('ignores a report about another release', async () => {
      api.get.mockResolvedValue({ data: status({ oneClick: { ...ready, report: { state: 'failed', version: '1.3.5' } } }) });
      show();
      await screen.findByRole('button', { name: 'Upgrade now' });
      expect(screen.queryByText(/rolled back/)).toBeNull();
    });

    it('says so when the request is refused', async () => {
      api.get.mockResolvedValue({ data: status({ oneClick: ready }) });
      api.post.mockRejectedValue(new Error('409'));
      show();
      fireEvent.click(await screen.findByRole('button', { name: 'Upgrade now' }));
      fireEvent.click(screen.getByRole('button', { name: 'Upgrade to 1.4.0' }));
      expect(await screen.findByText(/could not be requested/)).toBeTruthy();
    });
  });
});
