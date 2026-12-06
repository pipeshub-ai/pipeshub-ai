/**
 * The Labs "Response language" setting: the page shows the stored language, saves a change alone, and treats
 * a changed language as an unsaved change.
 */
import React from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { apiClient } from '@/lib/api';
import { i18n } from '@/lib/i18n';
import { useToastStore } from '@/lib/store/toast-store';
import LabsPage from '../page';
import { labsChanges, useLabsStore } from '../store';
import type { AvailableFlag } from '../api';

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

const FLAGS: AvailableFlag[] = [
  { key: 'ENABLE_MCP', label: 'Enable MCP Servers', description: '', defaultEnabled: false },
];

const get = vi.mocked(apiClient.get);
const post = vi.mocked(apiClient.post);

const serve = (responseLanguage?: string) =>
  get.mockImplementation(async (url: string) => {
    if (url.endsWith('/feature-flags/available')) return { data: { flags: FLAGS } };
    return {
      data: {
        fileUploadMaxSizeBytes: 30 * 1024 * 1024,
        featureFlags: { ENABLE_MCP: false },
        ...(responseLanguage === undefined ? {} : { responseLanguage }),
      },
    };
  });

beforeAll(async () => {
  await i18n.changeLanguage('en-US');
});

beforeEach(() => {
  useLabsStore.setState({ isLoading: true, overrides: {} });
  serve();
  post.mockResolvedValue({ data: {} });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const page = () => render(React.createElement(Theme, null, React.createElement(LabsPage)));
const picker = () => screen.findByRole('combobox', { name: i18n.t('workspace.labs.responseLanguage.title') });

describe('Labs response language', () => {
  it('shows the stored language', async () => {
    serve('Hindi');
    page();
    expect((await picker()).textContent).toContain('Hindi');
  });

  it('shows the default when none was stored, which older servers never send', async () => {
    page();
    expect((await picker()).textContent).toContain(i18n.t('workspace.labs.responseLanguage.default'));
  });

  it('saves a changed language alone, not the whole form', async () => {
    page();
    await picker();
    act(() => useLabsStore.getState().setResponseLanguage('Spanish'));
    fireEvent.click(await screen.findByRole('button', { name: /save/i }));
    await waitFor(() => expect(post).toHaveBeenCalled());
    expect(post.mock.calls[0]?.[1]).toEqual({ responseLanguage: 'Spanish', expected: { responseLanguage: '' } });
  });

  it('shows a stored language that is not in the list instead of a blank picker', async () => {
    serve('French (Canada)');
    page();
    expect((await picker()).textContent).toContain('French (Canada)');
  });

  it('says the language was saved, not that the upload limit was', async () => {
    useToastStore.getState().clearAll();
    page();
    await picker();
    act(() => useLabsStore.getState().setResponseLanguage('Spanish'));
    fireEvent.click(await screen.findByRole('button', { name: /save/i }));
    await waitFor(() => expect(post).toHaveBeenCalled());
    await waitFor(() => expect(useToastStore.getState().toasts.length).toBeGreaterThan(0));
    const titles = useToastStore.getState().toasts.map((t) => t.title);
    expect(titles).toEqual([i18n.t('workspace.labs.toasts.languageSaveSuccess')]);
  });

  it('clears the language by sending an empty one', async () => {
    serve('Hindi');
    page();
    await picker();
    act(() => useLabsStore.getState().setResponseLanguage(''));
    fireEvent.click(await screen.findByRole('button', { name: /save/i }));
    await waitFor(() => expect(post).toHaveBeenCalled());
    expect(post.mock.calls[0]?.[1]).toEqual({ responseLanguage: '', expected: { responseLanguage: 'Hindi' } });
  });
});

describe('labsChanges and the language', () => {
  const saved = { fileSizeLimitMb: 30 as const, featureFlags: {}, resets: [], responseLanguage: 'Hindi' };

  it('sends the language only when it changed', () => {
    expect(labsChanges({ ...saved }, saved, FLAGS)).toEqual({});
    expect(labsChanges({ ...saved, responseLanguage: 'French' }, saved, FLAGS)).toEqual({
      responseLanguage: 'French',
      expected: { responseLanguage: 'Hindi' },
    });
  });

  it('counts a changed language as an unsaved change until it is discarded', () => {
    useLabsStore.getState().setForm(saved, FLAGS);
    useLabsStore.getState().setResponseLanguage('French');
    expect(useLabsStore.getState().isDirty()).toBe(true);
    useLabsStore.getState().discardChanges();
    expect(useLabsStore.getState().isDirty()).toBe(false);
  });

  it('keeps an unsaved language when another admin saved first', () => {
    useLabsStore.getState().setForm(saved, FLAGS);
    useLabsStore.getState().setResponseLanguage('French');
    useLabsStore.getState().rebaseOnServer({
      fileUploadMaxSizeBytes: 30 * 1024 * 1024,
      featureFlags: {},
      responseLanguage: 'German',
    });
    expect(useLabsStore.getState().form.responseLanguage).toBe('French');
    expect(useLabsStore.getState().savedForm.responseLanguage).toBe('German');
  });
});
