import React from 'react';
import { describe, it, expect, afterEach, beforeEach, vi } from 'vitest';
import { render, cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

const api = vi.hoisted(() => ({ getConfig: vi.fn() }));
const addToast = vi.hoisted(() => vi.fn());

vi.mock('react-i18next', () => {
  const t = (k: string) => k;
  // The page's error toasts import the app's i18n setup, which needs initReactI18next.
  return { useTranslation: () => ({ t }), initReactI18next: { type: '3rdParty', init: () => undefined } };
});
vi.mock('next/navigation', () => ({ useRouter: () => ({ replace: vi.fn() }) }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui/lottie-loader', () => ({ LottieLoader: () => <div>loading</div> }));
vi.mock('@/app/components/ui/service-gate', () => ({
  ServiceGate: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}));
vi.mock('@/lib/store/user-store', () => ({
  useUserStore: (select: () => unknown) => select(),
  selectIsAdmin: () => true,
  selectIsProfileInitialized: () => true,
}));
vi.mock('@/lib/store/toast-store', () => ({
  useToastStore: (select: (s: unknown) => unknown) => select({ addToast }),
}));
vi.mock('@/lib/api/swr-cache', () => ({ SWR_NS: {}, revalidateSwrNamespace: vi.fn() }));
vi.mock('../api', () => ({ WebSearchApi: api }));
vi.mock('../components', () => ({
  WebSearchProviderRow: ({ meta, configured }: { meta: { type: string }; configured: unknown }) => (
    <div data-testid="provider-row">{`${meta.type}:${configured ? 'on' : 'off'}`}</div>
  ),
  ConfigurePanel: () => null,
  SendImagesRow: () => null,
}));
vi.mock('@/config', () => ({ WebSearchSettingsExtras: () => null }));
vi.mock('../../components/settings-save-bar', () => ({ SettingsSaveBar: () => null }));
vi.mock('../../components/confirmation-dialog', () => ({ ConfirmationDialog: () => null }));
vi.mock('@/app/(main)/workspace/components/settings-page-container', () => ({
  SettingsPageContainer: ({ children }: { children: React.ReactNode }) => <>{children}</>,
}));

import WebSearchPage from '../page';

const loaded = {
  providers: [{ providerKey: 'k', provider: 'serper', configuration: {}, isDefault: true }],
  configured: true,
  settings: { includeImages: false, maxImages: 3 },
  inherited: false,
};

const open = () =>
  render(
    <Theme>
      <WebSearchPage />
    </Theme>,
  );

beforeEach(() => {
  api.getConfig.mockReset();
  addToast.mockReset();
});
afterEach(cleanup);

describe('Web search page — loading the settings', () => {
  it('shows the rows when the read succeeds', async () => {
    api.getConfig.mockResolvedValue(loaded);
    open();
    expect(await screen.findByText('serper:on')).toBeTruthy();
    expect(screen.queryByText('workspace.webSearch.loadError')).toBeNull();
  });

  it('shows the failure and no provider rows, without a second toast, and recovers on retry', async () => {
    api.getConfig.mockRejectedValueOnce({ message: 'Server error' }).mockResolvedValue(loaded);
    open();
    expect(await screen.findByText('workspace.webSearch.loadError')).toBeTruthy();
    expect(screen.queryAllByTestId('provider-row')).toHaveLength(0);
    expect(addToast).not.toHaveBeenCalled();

    // The first "try again" belongs to the providers section; the images section has its own.
    fireEvent.click(screen.getAllByRole('button', { name: 'action.tryAgain' })[0]);

    expect(await screen.findByText('serper:on')).toBeTruthy();
    expect(screen.queryByText('workspace.webSearch.loadError')).toBeNull();
    expect(api.getConfig).toHaveBeenCalledTimes(2);
  });

  it('keeps the rows when a background reload fails', async () => {
    // No image settings in the first answer, so the images section offers a background reload.
    api.getConfig
      .mockResolvedValueOnce({ ...loaded, settings: undefined })
      .mockRejectedValue({ message: 'Server error' });
    open();
    await screen.findByText('serper:on');

    fireEvent.click(screen.getByRole('button', { name: 'action.tryAgain' }));

    await waitFor(() => expect(api.getConfig).toHaveBeenCalledTimes(2));
    expect(screen.getByText('serper:on')).toBeTruthy();
    expect(screen.queryByText('workspace.webSearch.loadError')).toBeNull();
  });
});
