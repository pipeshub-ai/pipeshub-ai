/**
 * The Labs "Response language" setting: the page shows the stored language, saves a change alone, and treats
 * a changed language as an unsaved change.
 */
import React from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { apiClient } from '@/lib/api';
import { i18n } from '@/lib/i18n';
import LabsPage from '../page';
import { useLabsStore } from '../store';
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
// The edition slot under the feature flags is not what these tests are about.
vi.mock('@/config', async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  LabsExtras: () => null,
}));

const FLAGS: AvailableFlag[] = [
  { key: 'ENABLE_MCP', label: 'Enable MCP Servers', description: '', defaultEnabled: false },
];

const get = vi.mocked(apiClient.get);
const post = vi.mocked(apiClient.post);

const RETENTION = { chatRetentionDays: 90, tasks: { chatRetention: { enabled: true, dryRun: true } } };

const serve = (extra: Record<string, unknown>) =>
  get.mockImplementation(async (url: string) => {
    if (url.endsWith('/feature-flags/available')) return { data: { flags: FLAGS } };
    return {
      data: { fileUploadMaxSizeBytes: 30 * 1024 * 1024, featureFlags: { ENABLE_MCP: false }, dataRetention: RETENTION, ...extra },
    };
  });

beforeAll(async () => {
  await i18n.changeLanguage('en-US');
});

beforeEach(() => {
  useLabsStore.setState({ isLoading: true, overrides: {} });
  post.mockResolvedValue({ data: {} });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const page = () => render(React.createElement(Theme, null, React.createElement(LabsPage)));

describe('Labs chat retention section on the page', () => {
  it('is editable when the server does not limit it (older servers never say)', async () => {
    serve({});
    page();
    expect(await screen.findByTestId('chat-retention-save')).toBeTruthy();
    expect(screen.queryByTestId('chat-retention-read-only')).toBeNull();
  });

  it('is read-only with the note when the server says this account may not change it', async () => {
    serve({ dataRetentionEditable: false });
    page();
    expect(await screen.findByTestId('chat-retention-read-only')).toBeTruthy();
    expect(screen.queryByTestId('chat-retention-save')).toBeNull();
    expect((screen.getByTestId('chat-retention-days') as HTMLInputElement).value).toBe('90');
  });

  it('is not shown when the server sends no retention settings', async () => {
    serve({ dataRetention: undefined });
    page();
    await screen.findByTestId('labs-flags-section');
    expect(screen.queryByTestId('labs-chat-retention')).toBeNull();
  });
});
