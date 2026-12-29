import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, render, screen, cleanup, fireEvent, waitFor } from '@testing-library/react';
import { LABS_SETTINGS_CHANGED } from '../../components/durable-default-notice';
import { Theme } from '@radix-ui/themes';

import en from '@/lib/i18n/locales/en-US.json';

type AvailableFlag = {
  key: string;
  label: string;
  description: string;
  descriptionKey?: string;
  defaultEnabled: boolean;
  advanced?: boolean;
};

const FLAGS: AvailableFlag[] = [
  { key: 'ENABLE_MCP', label: 'Enable MCP Servers', description: 'mcp', defaultEnabled: true },
  { key: 'ENABLE_ACTIONS', label: 'Enable Actions', description: 'actions', defaultEnabled: true },
  { key: 'ENABLE_PROJECTS', label: 'Enable Projects', description: 'projects', defaultEnabled: false },
  { key: 'ENABLE_SKILLS', label: 'Enable Skills', description: 'skills', defaultEnabled: true, beta: true },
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

vi.mock('@/app/(main)/workspace/components/settings-skeletons', () => ({
  LabsSkeleton: () => <div>loading</div>,
}));

vi.mock('../../connectors/components/vector-store-actions', () => ({
  VectorStoreActions: () => <div>vector-store-actions</div>,
}));

vi.mock('../../components', async () => ({
  SettingsPageHeader: ({ title }: { title: string }) => <h1>{title}</h1>,
  ...(await vi.importActual<typeof import('../../components/settings-row')>('../../components/settings-row')),
  ConfirmationDialog: () => null,
  SettingsSaveBar: ({ visible, onSave }: { visible: boolean; onSave: () => void }) =>
    visible ? <button onClick={onSave}>save-bar</button> : null,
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

// The edition slot the page renders after the feature flags; a stand-in shows whether the page renders it at all.
vi.mock('@/config', async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  LabsExtras: () => <div data-testid="labs-extras-slot" />,
}));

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

const ADVANCED_LABELS = [
  'Enable Vector Store Rebuild',
  'Move Deleted Records to the Trash',
  'Extract Named Entities',
  'Send User & Organization Context to Agents',
];

const REGULAR_LABELS = [
  'Enable MCP Servers',
  'Enable Actions',
  'Enable Projects',
  'Enable Skills',
];

beforeEach(() => {
  useLabsStore.setState({
    form: { fileSizeLimitMb: '', featureFlags: {} },
    savedForm: { fileSizeLimitMb: '', featureFlags: {} },
    availableFlags: [],
    errors: {},
    discardDialogOpen: false,
    isLoading: true,
  });
  vi.mocked(LabsApi.getSettings).mockResolvedValue({
    fileUploadMaxSizeBytes: 30 * 1024 * 1024,
    featureFlags: {},
  });
  vi.mocked(LabsApi.getAvailableFlags).mockResolvedValue(FLAGS);
});

afterEach(() => {
  cleanup();
});

function renderPage() {
  return render(
    <Theme>
      <LabsPage />
    </Theme>,
  );
}

describe('LabsPage edition slot', () => {
  it('renders the edition sections after the feature flags', async () => {
    renderPage();
    const slot = await screen.findByTestId('labs-extras-slot');
    const flags = await screen.findByTestId('labs-flags-section');
    expect(flags.compareDocumentPosition(slot) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });
});

describe('LabsPage feature flags', () => {
  it('shows regular flags and keeps advanced flags behind the accordion', async () => {
    renderPage();

    await waitFor(() => {
      expect(screen.getByText('Enable MCP Servers')).toBeTruthy();
    });

    for (const label of REGULAR_LABELS) {
      expect(screen.getByText(label)).toBeTruthy();
      expect(screen.getByRole('switch', { name: label })).toBeTruthy();
    }

    expect(screen.getByText(en.workspace.labs.featureFlags.advancedTitle)).toBeTruthy();
    expect(
      screen.getByRole('button', { name: /Show advanced feature flags/i }).getAttribute('aria-expanded'),
    ).toBe('false');

    for (const label of ADVANCED_LABELS) {
      expect(screen.queryByText(label)).toBeNull();
    }
  });

  it('reveals the five advanced flags when the accordion is opened', async () => {
    renderPage();

    const accordion = await screen.findByRole('button', {
      name: /Show advanced feature flags/i,
    });
    fireEvent.click(accordion);

    for (const label of ADVANCED_LABELS) {
      expect(screen.getByText(label)).toBeTruthy();
      expect(screen.getByRole('switch', { name: label })).toBeTruthy();
    }
    expect(accordion.getAttribute('aria-expanded')).toBe('true');
  });
});

describe('LabsPage flag descriptions', () => {
  it("shows the server's description, or the translation a flag names instead", async () => {
    vi.mocked(LabsApi.getAvailableFlags).mockResolvedValue([
      ...FLAGS,
      {
        key: 'ENABLE_TRANSLATED',
        label: 'Enable Translated',
        description: 'English text from the server',
        descriptionKey: 'workspace.labs.errors.fileSizeMax',
        defaultEnabled: false,
      },
    ]);
    renderPage();

    await waitFor(() => {
      expect(screen.getByText('Enable Translated')).toBeTruthy();
    });

    expect(screen.getByText(en.workspace.labs.errors.fileSizeMax)).toBeTruthy();
    expect(screen.queryByText('English text from the server')).toBeNull();
    expect(screen.getByText('mcp')).toBeTruthy();
  });
});

describe('LabsPage load failures', () => {
  // What an earlier visit leaves behind: the store outlives the page, here with unsaved edits.
  function leaveOldDirtyForm() {
    useLabsStore.setState({
      form: { fileSizeLimitMb: 5, featureFlags: {} },
      savedForm: { fileSizeLimitMb: 30, featureFlags: {} },
      availableFlags: FLAGS,
      isLoading: false,
    });
  }

  it.each(['getSettings', 'getAvailableFlags'] as const)(
    'offers no form and no save when %s fails, and Retry reloads both',
    async (failing) => {
      leaveOldDirtyForm();
      vi.mocked(LabsApi[failing]).mockRejectedValueOnce({ message: 'boom' });
      vi.mocked(LabsApi.getSettings).mockClear();
      vi.mocked(LabsApi.getAvailableFlags).mockClear();
      renderPage();

      expect((await screen.findByRole('alert')).textContent).toContain(
        (en.workspace.labs as Record<string, unknown>).loadError ?? 'workspace.labs.loadError',
      );
      expect(screen.queryByRole('spinbutton')).toBeNull();
      expect(screen.queryByRole('switch')).toBeNull();
      expect(screen.queryByText('save-bar')).toBeNull();
      expect(LabsApi.saveSettings).not.toHaveBeenCalled();

      fireEvent.click(screen.getByRole('button', { name: en.action.tryAgain }));

      expect(((await screen.findByRole('spinbutton')) as HTMLInputElement).value).toBe('30');
      expect(screen.getByText('Enable MCP Servers')).toBeTruthy();
      expect(screen.queryByRole('alert')).toBeNull();
      expect(screen.queryByText('save-bar')).toBeNull();
      expect(LabsApi.getSettings).toHaveBeenCalledTimes(2);
      expect(LabsApi.getAvailableFlags).toHaveBeenCalledTimes(2);
    },
  );

  it('does not offer an earlier visit\'s form while the new load is pending', () => {
    leaveOldDirtyForm();
    vi.mocked(LabsApi.getSettings).mockReturnValue(new Promise(() => {}));
    renderPage();

    expect(screen.getByText('loading')).toBeTruthy();
    expect(screen.queryByText('save-bar')).toBeNull();
  });

  it('still saves the loaded values after a successful load', async () => {
    vi.mocked(LabsApi.saveSettings).mockResolvedValue([]);
    renderPage();

    fireEvent.change(await screen.findByRole('spinbutton'), { target: { value: '40' } });
    fireEvent.click(screen.getByText('save-bar'));

    await waitFor(() =>
      // Only what was changed is sent, with the value this page had loaded.
      expect(LabsApi.saveSettings).toHaveBeenCalledWith(
        {
          fileUploadMaxSizeBytes: 40 * 1024 * 1024,
          expected: { fileUploadMaxSizeBytes: 30 * 1024 * 1024 },
        },
        false, // an ordinary save, not the replacement of unreadable settings
      ),
    );
  });
});

describe('LabsPage upload limit check', () => {
  // 1 GB is the largest the API takes; 100000 bytes shows as 0 MB, which this form would refuse if it were typed.
  it.each([1024 * 1024 * 1024, 100000])('saves a flag while the stored limit is %i bytes', async (bytes) => {
    vi.mocked(LabsApi.saveSettings).mockReset().mockResolvedValue([]);
    vi.mocked(LabsApi.getSettings).mockResolvedValue({ fileUploadMaxSizeBytes: bytes, featureFlags: {} });
    renderPage();

    fireEvent.click(await screen.findByRole('switch', { name: 'Enable Projects' }));
    fireEvent.click(screen.getByText('save-bar'));

    await waitFor(() =>
      expect(LabsApi.saveSettings).toHaveBeenCalledWith(
        { featureFlags: { ENABLE_PROJECTS: true }, expected: { featureFlags: { ENABLE_PROJECTS: false } } },
        false,
      ),
    );
  });

  it.each([
    ['1.7', 'fileSizeWhole'],
    ['1025', 'fileSizeMax'],
    ['0', 'fileSizeMin'],
  ] as const)('refuses %s and saves nothing', async (typed, error) => {
    vi.mocked(LabsApi.saveSettings).mockReset();
    renderPage();

    fireEvent.change(await screen.findByRole('spinbutton'), { target: { value: typed } });
    fireEvent.click(screen.getByText('save-bar'));

    expect(await screen.findByText(en.workspace.labs.errors[error])).toBeTruthy();
    expect(LabsApi.saveSettings).not.toHaveBeenCalled();
  });
});

describe('LabsPage reload after a failed load', () => {
  it('keeps the error until a reload succeeds', async () => {
    vi.mocked(LabsApi.getSettings).mockRejectedValueOnce({ message: 'boom' });
    renderPage();
    expect(await screen.findByRole('alert')).toBeTruthy();

    let answer: (v: unknown) => void = () => {};
    vi.mocked(LabsApi.getSettings).mockReturnValueOnce(new Promise((resolve) => { answer = resolve as (v: unknown) => void; }) as never);
    act(() => { window.dispatchEvent(new Event(LABS_SETTINGS_CHANGED)); });
    expect(screen.getByRole('alert')).toBeTruthy();
    expect(screen.queryByText('save-bar')).toBeNull();

    await act(async () => answer({ fileUploadMaxSizeBytes: 30 * 1024 * 1024, featureFlags: {} }));
    expect(await screen.findByRole('spinbutton')).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
  });
});
