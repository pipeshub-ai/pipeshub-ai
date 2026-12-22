/**
 * A Labs save the server keeps but has something to say about: `LabsApi.saveSettings` returns the response's
 * `warnings`, and the page shows them in a warning toast, with the server's messages as its text. One toast
 * shows at a time, so the warning comes last and carries every message.
 */
import React from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { apiClient } from '@/lib/api';
import { i18n } from '@/lib/i18n';
import { useToastStore } from '@/lib/store/toast-store';
import LabsPage from '../page';
import { useLabsStore } from '../store';
import { LabsApi, type AvailableFlag } from '../api';

vi.mock('@/lib/api', () => ({
  apiClient: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));
vi.mock('next/navigation', () => ({ useRouter: () => ({ replace: vi.fn() }) }));
vi.mock('@/lib/store/user-store', () => ({
  useUserStore: (selector: (s: { isAdmin: boolean; isInitialized: boolean }) => unknown) =>
    selector({ isAdmin: true, isInitialized: true }),
  selectIsAdmin: (s: { isAdmin: boolean }) => s.isAdmin,
  selectRefreshedIsAdmin: (s: { isAdmin: boolean }) => s.isAdmin,
  selectIsProfileInitialized: (s: { isInitialized: boolean }) => s.isInitialized,
}));
vi.mock('@/lib/store/feature-flags-store', () => ({
  useFeatureFlagsStore: (selector: (s: { fetchFlags: () => void }) => unknown) => selector({ fetchFlags: () => undefined }),
}));
vi.mock('../../connectors/components/vector-store-actions', () => ({ VectorStoreActions: () => null }));
// The slot after the feature flags has its own tests; it plays no part in a save.
vi.mock('@/config', async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  LabsExtras: () => null,
}));

const FLAGS: AvailableFlag[] = [
  { key: 'ENABLE_MCP', label: 'Enable MCP Servers', description: '', defaultEnabled: false },
];

const get = vi.mocked(apiClient.get);
const post = vi.mocked(apiClient.post);

const FIRST = { code: 'first_step_not_finished', message: 'Saved. The first step could not finish; try again later.' };
const SECOND = { code: 'second_step_not_finished', message: 'Saved. The second step could not finish.' };

beforeAll(async () => {
  await i18n.changeLanguage('en-US');
});

beforeEach(() => {
  useLabsStore.setState({ isLoading: true, overrides: {} });
  useToastStore.getState().clearAll();
  get.mockImplementation(async (url: string) => {
    if (url.endsWith('/feature-flags/available')) return { data: { flags: FLAGS } };
    return { data: { fileUploadMaxSizeBytes: 30 * 1024 * 1024, featureFlags: { ENABLE_MCP: false } } };
  });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

/** Saves a changed response language through the page and returns the toast left showing. */
async function saveThroughPage() {
  render(React.createElement(Theme, null, React.createElement(LabsPage)));
  await screen.findByRole('combobox', { name: i18n.t('workspace.labs.responseLanguage.title') });
  act(() => useLabsStore.getState().setResponseLanguage('Spanish'));
  fireEvent.click(await screen.findByRole('button', { name: /save/i }));
  await waitFor(() => expect(post).toHaveBeenCalled());
  await waitFor(() => expect(useToastStore.getState().toasts.length).toBeGreaterThan(0));
  return useToastStore
    .getState()
    .toasts.filter((toast) => !toast.isExiting && !toast.isWaiting)
    .map(({ variant, title, description }) => ({ variant, title, description }));
}

const saved = {
  variant: 'success',
  title: i18n.t('workspace.labs.toasts.languageSaveSuccess', { lng: 'en-US' }),
  description: i18n.t('workspace.labs.toasts.languageSaveSuccessDescription', { lng: 'en-US' }),
};

describe('Labs save warnings', () => {
  it('shows the warnings in one warning toast with the server messages, in place of the save toast', async () => {
    post.mockResolvedValue({ data: { message: 'Platform settings saved', warnings: [FIRST, SECOND] } });

    await expect(LabsApi.saveSettings({ responseLanguage: 'Spanish' })).resolves.toEqual([FIRST, SECOND]);

    const title = i18n.t('workspace.labs.toasts.saveWarning');
    expect(title).toBe('Saved, with a warning');
    // Every title that reached the store, in order: the success toast leaves after a 240 ms exit, so on a slow
    // machine it can be gone before the store is read.
    const raised: string[] = [];
    const unsubscribe = useToastStore.subscribe((state) => {
      state.toasts.forEach((toast) => {
        if (!raised.includes(toast.title)) raised.push(toast.title);
      });
    });
    try {
      expect(await saveThroughPage()).toEqual([
        { variant: 'warning', title, description: `${FIRST.message} ${SECOND.message}` },
      ]);
    } finally {
      unsubscribe();
    }
    // The success toast was raised first and made way for the warning.
    expect(raised).toEqual([saved.title, title]);
  });

  it('adds no toast when the response has no warnings', async () => {
    post.mockResolvedValue({ data: { message: 'Platform settings saved' } });

    await expect(LabsApi.saveSettings({ responseLanguage: 'Spanish' })).resolves.toEqual([]);
    expect(await saveThroughPage()).toEqual([saved]);
  });

  it.each([
    ['a string', 'not a list'],
    ['an object', { code: 'x', message: 'y' }],
    ['null', null],
  ])('ignores a warnings field that is %s, and the save still succeeds', async (_kind, warnings) => {
    post.mockResolvedValue({ data: { message: 'Platform settings saved', warnings } });

    await expect(LabsApi.saveSettings({ responseLanguage: 'Spanish' })).resolves.toEqual([]);
    expect(await saveThroughPage()).toEqual([saved]);
  });

  it('skips entries without a code or message and shows the rest', async () => {
    post.mockResolvedValue({
      data: { warnings: [null, 'text', { code: 'no_message' }, { message: 'no code' }, { code: 'empty', message: '' }, FIRST] },
    });

    await expect(LabsApi.saveSettings({ responseLanguage: 'Spanish' })).resolves.toEqual([FIRST]);
    expect(await saveThroughPage()).toEqual([
      { variant: 'warning', title: i18n.t('workspace.labs.toasts.saveWarning'), description: FIRST.message },
    ]);
  });

  it('returns no warnings when the response has no body', async () => {
    post.mockResolvedValue({});
    await expect(LabsApi.saveSettings({ responseLanguage: 'Spanish' })).resolves.toEqual([]);
  });
});
