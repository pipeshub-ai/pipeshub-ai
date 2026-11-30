/**
 * ENGINE-SETUP's workspace banner: an org admin, while the harness is on and no coding engine is ready, reads one
 * line linking to the checklist. Dismissed, it stays away until a check fails that was not failing then. The
 * dev/test override's weaker-isolation warning stays with it and cannot be dismissed.
 */
import React from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { apiClient } from '@/lib/api';
import { i18n } from '@/lib/i18n';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { EngineSetupBanner } from '../components/engine-setup-banner';
import { ENGINE_SETUP_READ } from '../ai-accounts/engine-setup';
import { toCodingEngineView } from '../ai-accounts/api';

const who = vi.hoisted(() => ({ isAdmin: true }));

vi.mock('@/lib/api', () => ({
  apiClient: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));
vi.mock('@/lib/store/user-store', () => ({
  useUserStore: (selector: (s: { isAdmin: boolean; isInitialized: boolean }) => unknown) =>
    selector({ isAdmin: who.isAdmin, isInitialized: true }),
  selectIsAdmin: (s: { isAdmin: boolean }) => s.isAdmin,
  selectIsProfileInitialized: (s: { isInitialized: boolean }) => s.isInitialized,
}));
vi.mock('@/lib/utils/jwt', () => ({ getOrgIdFromToken: () => 'org-1' }));

type Json = Record<string, unknown>;

const setupFailing = (...failing: string[]): Json => ({
  ready: failing.length === 0,
  readyEngines: failing.length === 0 ? ['codex'] : [],
  checks: ['engine_sandbox', 'engine_runs', 'isolation', 'images', 'models', 'labs'].map((id) =>
    failing.includes(id) ? { id, state: 'action_needed', fix: { kind: 'doc_link', value: 'https://example.test' } } : { id, state: 'ok' },
  ),
});

let view: Json;

beforeAll(async () => {
  await i18n.changeLanguage('en-US');
});

beforeEach(() => {
  who.isAdmin = true;
  window.localStorage.clear();
  view = { engines: [{ kind: 'codex', available: false }], orgDefault: null, choice: 'org_default', setup: setupFailing('engine_runs') };
  vi.mocked(apiClient.get).mockImplementation(async () => ({ data: view }));
  useFeatureFlagsStore.setState({ agentHarness: { harnessOn: true, useHarness: true } as never });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const banner = () => render(<Theme><EngineSetupBanner /></Theme>);

describe('ES-BANNER: the admin banner', () => {
  it('ES-BANNER-1: no engine ready: one line linking to the checklist', async () => {
    banner();
    const line = await screen.findByTestId('engine-setup-banner');
    expect(line.textContent).toContain("Coding engines aren't ready yet.");
    expect(within(line).getByRole('link', { name: 'Open the setup checklist' }).getAttribute('href')).toBe(
      '/workspace/ai-access#engine-setup',
    );
  });

  it('ES-BANNER-2: dismissed, it stays away for the same failing checks, and comes back for a new one', async () => {
    banner();
    fireEvent.click(within(await screen.findByTestId('engine-setup-banner')).getByRole('button', { name: 'Dismiss' }));
    expect(screen.queryByTestId('engine-setup-banner')).toBeNull();
    cleanup();

    banner();
    await waitFor(() => expect(apiClient.get).toHaveBeenCalledTimes(2));
    expect(screen.queryByTestId('engine-setup-banner')).toBeNull();
    cleanup();

    // The dismissed check fixed, though still not ready: nothing new failed, so it stays away.
    view = { ...view, setup: { ...setupFailing(), ready: false, readyEngines: [] } };
    banner();
    await waitFor(() => expect(apiClient.get).toHaveBeenCalledTimes(3));
    expect(screen.queryByTestId('engine-setup-banner')).toBeNull();
    cleanup();

    view = { ...view, setup: setupFailing('engine_runs', 'isolation') };
    banner();
    expect(await screen.findByTestId('engine-setup-banner')).toBeTruthy();
  });

  it('ES-BANNER-3: a re-check on the page that fixes setup takes the line away', async () => {
    banner();
    await screen.findByTestId('engine-setup-banner');
    act(() => {
      window.dispatchEvent(
        new CustomEvent(ENGINE_SETUP_READ, { detail: toCodingEngineView({ ...view, setup: setupFailing() }) }),
      );
    });
    expect(screen.queryByTestId('engine-setup-banner')).toBeNull();
  });

  it('ES-BANNER-7: a first read that answers after a re-check on the page does not bring the line back', async () => {
    let answer: (value: { data: Json }) => void = () => undefined;
    vi.mocked(apiClient.get).mockImplementationOnce(() => new Promise((resolve) => (answer = resolve)));
    banner();
    await waitFor(() => expect(apiClient.get).toHaveBeenCalledTimes(1));
    act(() => {
      window.dispatchEvent(
        new CustomEvent(ENGINE_SETUP_READ, { detail: toCodingEngineView({ ...view, setup: setupFailing() }) }),
      );
    });
    await act(async () => {
      answer({ data: { ...view, setup: setupFailing('engine_runs') } });
    });
    expect(screen.queryByTestId('engine-setup-banner')).toBeNull();
  });

  it('ES-BANNER-4: the weaker-isolation warning stays, and has nothing to dismiss', async () => {
    view = { ...view, withoutGvisor: true, setup: setupFailing() };
    banner();
    const warning = await screen.findByTestId('engine-weaker-isolation');
    expect(warning.textContent).toBe('warningCoding engines run without gVisor — weaker isolation');
    expect(within(warning).queryByRole('button')).toBeNull();
    expect(screen.queryByTestId('engine-setup-banner')).toBeNull();
  });

  it('ES-BANNER-5: nothing for a member, nor while the org harness is off (no read either)', async () => {
    who.isAdmin = false;
    banner();
    cleanup();
    who.isAdmin = true;
    useFeatureFlagsStore.setState({ agentHarness: { harnessOn: false, useHarness: false } as never });
    banner();
    await Promise.resolve();
    expect(apiClient.get).not.toHaveBeenCalled();
    expect(screen.queryByTestId('engine-setup-banner')).toBeNull();
  });

  it('ES-BANNER-6: storage that throws still shows the line and lets it be dismissed for the page', async () => {
    const spy = vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
      throw new Error('blocked');
    });
    const set = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new Error('blocked');
    });
    try {
      banner();
      fireEvent.click(within(await screen.findByTestId('engine-setup-banner')).getByRole('button', { name: 'Dismiss' }));
      expect(screen.queryByTestId('engine-setup-banner')).toBeNull();
    } finally {
      spy.mockRestore();
      set.mockRestore();
    }
  });
});
