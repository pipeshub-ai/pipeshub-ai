import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, cleanup, fireEvent, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

type AvailableFlag = {
  key: string;
  label: string;
  description: string;
  defaultEnabled: boolean;
  advanced?: boolean;
};

const FLAGS: AvailableFlag[] = [
  { key: 'ENABLE_MCP', label: 'Enable MCP Servers', description: 'mcp', defaultEnabled: true },
  { key: 'ENABLE_ACTIONS', label: 'Enable Actions', description: 'actions', defaultEnabled: true },
  { key: 'ENABLE_PROJECTS', label: 'Enable Projects', description: 'projects', defaultEnabled: false },
  { key: 'ENABLE_SKILLS', label: 'Enable Skills (Beta)', description: 'skills', defaultEnabled: true },
  {
    key: 'ENABLE_VECTOR_STORE_REBUILD',
    label: 'Enable Vector Store Rebuild',
    description: 'rebuild',
    defaultEnabled: false,
    advanced: true,
  },
  {
    key: 'ENABLE_SOFT_DELETE',
    label: 'Move Deleted Records to the Trash',
    description: 'trash',
    defaultEnabled: false,
    advanced: true,
  },
  {
    key: 'ENABLE_NAMED_ENTITY_EXTRACTION',
    label: 'Extract Named Entities',
    description: 'entities',
    defaultEnabled: false,
    advanced: true,
  },
  {
    key: 'ENABLE_USER_CONTEXT',
    label: 'Send User & Organization Context to Agents',
    description: 'context',
    defaultEnabled: true,
    advanced: true,
  },
];

vi.mock('next/navigation', () => ({
  useRouter: () => ({ replace: vi.fn() }),
}));

vi.mock('@/lib/store/user-store', () => ({
  useUserStore: (selector: (s: { isAdmin: boolean; isProfileInitialized: boolean }) => unknown) =>
    selector({ isAdmin: true, isProfileInitialized: true }),
  selectIsAdmin: (s: { isAdmin: boolean }) => s.isAdmin,
  selectRefreshedIsAdmin: (s: { isAdmin: boolean }) => s.isAdmin,
  selectIsProfileInitialized: (s: { isProfileInitialized: boolean }) => s.isProfileInitialized,
}));

vi.mock('@/lib/store/feature-flags-store', () => ({
  useFeatureFlagsStore: (selector: (s: { fetchFlags: () => Promise<void> }) => unknown) =>
    selector({ fetchFlags: vi.fn() }),
}));

vi.mock('@/lib/store/toast-store', () => ({
  useToastStore: (selector: (s: { addToast: () => void }) => unknown) =>
    selector({ addToast: vi.fn() }),
}));

vi.mock('@/app/components/ui/lottie-loader', () => ({
  LottieLoader: () => <div>loading</div>,
}));

vi.mock('../../connectors/components/vector-store-actions', () => ({
  VectorStoreActions: () => <div>vector-store-actions</div>,
}));

vi.mock('../../components', async () => ({
  SettingsPageHeader: ({ title }: { title: string }) => <h1>{title}</h1>,
  ...(await vi.importActual<typeof import('../../components/settings-row')>('../../components/settings-row')),
  ConfirmationDialog: () => null,
  SettingsSaveBar: ({ visible, onSave }: { visible: boolean; onSave: () => void }) =>
    visible ? <button onClick={onSave}>Save</button> : null,
  SettingsSection: ({
    children,
    title,
  }: {
    children: React.ReactNode;
    title?: string;
  }) => (
    <div>
      {title}
      {children}
    </div>
  ),
}));

vi.mock('react-i18next', async () => {
  const { default: locale } = await import('@/lib/i18n/locales/en-US.json');
  return {
    useTranslation: () => ({
      t: (key: string, fallback?: string) => {
        const parts = key.split('.');
        let cur: unknown = locale;
        for (const part of parts) {
          if (typeof cur !== 'object' || cur === null || !(part in cur)) {
            return typeof fallback === 'string' ? fallback : key;
          }
          cur = (cur as Record<string, unknown>)[part];
        }
        return typeof cur === 'string' ? cur : typeof fallback === 'string' ? fallback : key;
      },
    }),
    initReactI18next: { type: '3rdParty', init: () => undefined },
  };
});

vi.mock('../api', () => ({
  MAX_FILE_SIZE_LIMIT_MB: 1024,
  bytesToMb: (bytes: number) => Math.round(bytes / (1024 * 1024)),
  mbToBytes: (mb: number) => mb * 1024 * 1024,
  LabsApi: {
    getSettings: vi.fn(),
    getAvailableFlags: vi.fn(),
    saveSettings: vi.fn(),
  },
}));

import LabsPage from '../page';
import { LabsApi } from '../api';
import { useLabsStore } from '../store';
import { isStoredSettingsErrorShownInline } from '@/lib/api/stored-settings-error';

/** What the API client hands a page for a 503 CONFIG_UNREADABLE. */
const unreadable = () => ({
  type: 'SERVER_ERROR',
  message: 'x',
  statusCode: 503,
  originalError: { response: { status: 503, data: { error: { code: 'CONFIG_UNREADABLE' } } } },
});

beforeEach(() => {
  useLabsStore.setState({
    form: { fileSizeLimitMb: '', featureFlags: {} },
    savedForm: { fileSizeLimitMb: '', featureFlags: {} },
    availableFlags: [],
    errors: {},
    discardDialogOpen: false,
    isLoading: true,
  });
  vi.mocked(LabsApi.getAvailableFlags).mockResolvedValue(FLAGS);
  vi.mocked(LabsApi.saveSettings).mockReset().mockResolvedValue(undefined);
});

afterEach(() => cleanup());

const renderPage = () =>
  render(
    <Theme>
      <LabsPage />
    </Theme>,
  );

describe('LabsPage when the stored platform settings cannot be read', () => {
  it('says so in one note and shows no form to save over them', async () => {
    const failure = unreadable();
    vi.mocked(LabsApi.getSettings).mockRejectedValue(failure);
    renderPage();

    expect(await screen.findByTestId('stored-settings-banner')).toBeTruthy();
    expect(isStoredSettingsErrorShownInline(failure)).toBe(true);
    expect(screen.queryByText('Enable MCP Servers')).toBeNull();
  });

  it('asks for no secret, because these settings hold none', async () => {
    vi.mocked(LabsApi.getSettings).mockRejectedValue(unreadable());
    renderPage();

    expect((await screen.findByTestId('stored-settings-banner')).textContent).not.toMatch(/secret\b/);
    fireEvent.click(screen.getByTestId('stored-settings-replace'));
    const note = screen.getByTestId('stored-settings-replacing').textContent;
    expect(note).not.toMatch(/secret/i);
    expect(note).toMatch(/every setting/);
  });

  it('lets the admin replace them by saving the form as an explicit replacement', async () => {
    vi.mocked(LabsApi.getSettings).mockRejectedValue(unreadable());
    renderPage();

    fireEvent.click(await screen.findByTestId('stored-settings-replace'));
    expect(screen.getByTestId('stored-settings-replacing')).toBeTruthy();
    fireEvent.change(screen.getByRole('spinbutton'), { target: { value: '30' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    await waitFor(() => expect(LabsApi.saveSettings).toHaveBeenCalledTimes(1));
    const [payload, replace] = vi.mocked(LabsApi.saveSettings).mock.calls[0];
    expect(replace).toBe(true);
    expect(payload.fileUploadMaxSizeBytes).toBe(30 * 1024 * 1024);
    // Every setting the form shows, the response language included (none chosen here).
    expect(payload.responseLanguage).toBe('');
    await waitFor(() => expect(screen.queryByTestId('stored-settings-replacing')).toBeNull());
    expect(screen.queryByTestId('stored-settings-banner')).toBeNull();
  });

  it('saves readable settings as an ordinary save', async () => {
    vi.mocked(LabsApi.getSettings).mockResolvedValue({ fileUploadMaxSizeBytes: 30 * 1024 * 1024, featureFlags: {} });
    renderPage();

    fireEvent.change(await screen.findByRole('spinbutton'), { target: { value: '40' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(LabsApi.saveSettings).toHaveBeenCalledTimes(1));
    expect(vi.mocked(LabsApi.saveSettings).mock.calls[0][1]).toBe(false);
    expect(screen.queryByTestId('stored-settings-banner')).toBeNull();
  });
});
