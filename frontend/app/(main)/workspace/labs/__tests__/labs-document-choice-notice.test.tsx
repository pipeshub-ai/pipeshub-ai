/**
 * The Labs page tells an admin, as a read-only notice, what this build does not include. It has no toggle and does
 * not say anything is on; the words come from the locale files, in every language the app ships.
 */
import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, cleanup, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import fs from 'node:fs';
import path from 'node:path';

import en from '@/lib/i18n/locales/en-US.json';
import { SUPPORTED_LNG_KEYS } from '@/lib/i18n/supported-languages';

const FLAGS = [{ key: 'ENABLE_MCP', label: 'Enable MCP Servers', description: 'mcp', defaultEnabled: true }];

import { EnterpriseFeatureNotice } from '@/app/components/ui/enterprise-badge';
import { LabsExtras as OssLabsExtras } from '../components/labs-extras';

// The shared page with this build's default for the extension point, whichever build runs the test. The slot reads
// the default at render time: the default itself imports this module.
vi.mock('@/config', async () => ({
  LabsExtras: () => <OssLabsExtras />,
  EnterpriseFeatureNotice,
}));

vi.mock('@/lib/navigation', () => ({
  Link: ({ children, href }: { children: React.ReactNode; href: string }) => <a href={href}>{children}</a>,
}));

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

vi.mock('../../components', () => ({
  ConfirmationDialog: () => null,
  SettingsSaveBar: () => null,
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
  SettingsRow: () => null,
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

const APPROVED_TEXT =
  'Recognising versions and copies of the same document, and asking which one to use, is part of the Enterprise Edition.';

beforeEach(() => {
  useLabsStore.setState({
    form: { fileSizeLimitMb: '', featureFlags: {} },
    savedForm: { fileSizeLimitMb: '', featureFlags: {} },
    availableFlags: [],
    errors: {},
    discardDialogOpen: false,
    isLoading: true,
  });
  vi.mocked(LabsApi.getSettings).mockResolvedValue({ fileUploadMaxSizeBytes: 30 * 1024 * 1024, featureFlags: {} });
  vi.mocked(LabsApi.getAvailableFlags).mockResolvedValue(FLAGS);
});

afterEach(() => cleanup());

const renderPage = () =>
  render(
    <Theme>
      <LabsPage />
    </Theme>,
  );

describe('the Labs page notice about choosing between copies of a document', () => {
  it('shows the approved wording, from the locale file, once the page has loaded', async () => {
    expect(en.workspace.labs.documentChoiceNotice).toBe(APPROVED_TEXT);
    renderPage();
    await waitFor(() => expect(screen.getByText('Enable MCP Servers')).toBeTruthy());
    expect(screen.getByText(APPROVED_TEXT)).toBeTruthy();
    expect(screen.getByTestId('labs-document-choice-notice').textContent).toContain(APPROVED_TEXT);
  });

  it('is a notice only: no switch, button or flag stands for it', async () => {
    renderPage();
    const notice = await screen.findByTestId('labs-document-choice-notice');
    expect(notice.querySelector('[role="switch"], button, input')).toBeNull();
    // The only switch on the page is the flag the API listed.
    expect(screen.getAllByRole('switch').map((el) => el.getAttribute('aria-label'))).toEqual(['Enable MCP Servers']);
  });

  it('shows even when the API lists no flags', async () => {
    vi.mocked(LabsApi.getAvailableFlags).mockResolvedValue([]);
    renderPage();
    expect(await screen.findByText(APPROVED_TEXT)).toBeTruthy();
  });

  it('is worded in every locale the app ships, keeping "Enterprise Edition" as the product name', () => {
    const dir = path.resolve(__dirname, '../../../../../lib/i18n/locales');
    const files = fs.readdirSync(dir).filter((f) => f.endsWith('.json'));
    // Every supported language has a file, and no other file is there.
    expect(files.map((f) => f.replace(/\.json$/, '')).sort()).toEqual([...SUPPORTED_LNG_KEYS].sort());
    for (const file of files) {
      const locale = JSON.parse(fs.readFileSync(path.join(dir, file), 'utf-8'));
      const text = locale.workspace.labs.documentChoiceNotice as string;
      expect(typeof text, file).toBe('string');
      expect(text.length, file).toBeGreaterThan(20);
      expect(text, file).toContain('Enterprise Edition');
    }
  });
});
