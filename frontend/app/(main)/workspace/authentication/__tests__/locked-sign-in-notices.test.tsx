import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import en from '@/lib/i18n/locales/en-US.json';

vi.mock('next/navigation', () => ({ useRouter: () => ({ replace: vi.fn(), push: vi.fn() }) }));
vi.mock('@/lib/store/user-store', () => ({
  useUserStore: (selector: (s: { isAdmin: boolean; isProfileInitialized: boolean }) => unknown) =>
    selector({ isAdmin: true, isProfileInitialized: true }),
  selectIsAdmin: (s: { isAdmin: boolean }) => s.isAdmin,
  selectIsProfileInitialized: (s: { isProfileInitialized: boolean }) => s.isProfileInitialized,
}));
vi.mock('@/lib/hooks/use-enterprise-prompt', () => ({ useEnterprisePrompt: () => true }));
vi.mock('@/lib/store/toast-store', () => ({
  useToastStore: (selector: (s: { addToast: () => void }) => unknown) => selector({ addToast: vi.fn() }),
}));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));

const api = vi.hoisted(() => ({
  getAuthMethods: vi.fn(),
  getSignInRemovalStatus: vi.fn(),
  checkSmtpConfigured: vi.fn(),
  getGoogleConfig: vi.fn(),
  getMicrosoftConfig: vi.fn(),
  getSamlConfig: vi.fn(),
}));
vi.mock('../api', async (importOriginal) => {
  const real = await importOriginal<typeof import('../api')>();
  return {
    ...real,
    AuthMethodsApi: { ...real.AuthMethodsApi, getAuthMethods: api.getAuthMethods, getSignInRemovalStatus: api.getSignInRemovalStatus },
    SmtpApi: { ...real.SmtpApi, checkSmtpConfigured: api.checkSmtpConfigured },
    AuthConfigApi: {
      ...real.AuthConfigApi,
      getGoogleConfig: api.getGoogleConfig,
      getMicrosoftConfig: api.getMicrosoftConfig,
      getSamlConfig: api.getSamlConfig,
    },
  };
});

const seatLimit = vi.hoisted(() => ({ refusing: false }));
vi.mock('@/app/components/license-notices/use-license-notice', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/app/components/license-notices/use-license-notice')>()),
  useLicenseNotice: () => ({ seatLimit }),
}));

import AuthenticationPage from '../authenticationPage';

const ONE_STEP = [{ order: 1, allowedMethods: [{ type: 'password' }] }];

const renderPage = (unavailableMethods: string[], authMethods: unknown = ONE_STEP, emailReady = true) => {
  api.getAuthMethods.mockResolvedValue({ authMethods, unavailableMethods });
  api.getSignInRemovalStatus.mockResolvedValue({ removedMethods: [], peopleWithoutPassword: [] });
  api.checkSmtpConfigured.mockResolvedValue(emailReady);
  api.getGoogleConfig.mockResolvedValue(null);
  api.getMicrosoftConfig.mockResolvedValue(null);
  api.getSamlConfig.mockResolvedValue(null);
  return render(
    <Theme>
      <AuthenticationPage />
    </Theme>
  );
};

const noticeTitled = async (title: string) =>
  (await screen.findByText(title)).closest('[data-testid="enterprise-feature-notice"]') as HTMLElement;

afterEach(cleanup);

describe('locked sign-in methods on the Authentication page', () => {
  it('without a key: SAML says Business and Enterprise, OpenID Connect says Enterprise', async () => {
    renderPage(['samlSso']);
    const saml = await noticeTitled(en.workspace.authentication.lockedSaml.title);
    expect(within(saml).getByText(en.common.enterprise.labelBusiness)).toBeTruthy();
    expect(within(saml).getByRole('link', { name: en.workspace.enterprise.seePlans })).toBeTruthy();
    const oidc = await noticeTitled(en.workspace.authentication.lockedOidc.title);
    expect(within(oidc).getByText(en.common.enterprise.label)).toBeTruthy();
    expect(within(oidc).queryByText(en.common.enterprise.labelBusiness)).toBeNull();
    // Each says its own plan: no notice names both features any more.
    expect(screen.getAllByTestId('enterprise-feature-notice')).toHaveLength(2);
  });

  it('over the licensed seats: SAML says why it is off and links to the License page, not to the plans', async () => {
    seatLimit.refusing = true;
    renderPage(['samlSso']);
    const saml = await noticeTitled(en.workspace.authentication.lockedSaml.title);
    seatLimit.refusing = false;
    expect(within(saml).getByText(en.licenseNotices.seatsRefusing)).toBeTruthy();
    expect(within(saml).getByRole('link', { name: en.licenseNotices.openLicensePage }).getAttribute('href')).toContain('/workspace/license');
    expect(within(saml).queryByRole('link', { name: en.workspace.enterprise.seePlans })).toBeNull();
    expect(within(saml).queryByText(en.common.enterprise.labelBusiness)).toBeNull();
  });

  it('with a key that turns SAML on: only OpenID Connect stays locked', async () => {
    renderPage([]);
    await noticeTitled(en.workspace.authentication.lockedOidc.title);
    expect(screen.queryByText(en.workspace.authentication.lockedSaml.title)).toBeNull();
    expect(screen.getAllByTestId('enterprise-feature-notice')).toHaveLength(1);
    // SAML is a method row to switch on instead.
    expect(screen.getByText('SAML SSO')).toBeTruthy();
  });
});

describe('the stored sign-in policy on the Authentication page', () => {
  const editButton = () => screen.queryByRole('button', { name: new RegExp(en.workspace.aiModels.actionEdit) });

  it('when it cannot be read: an error with Try again, no switches and no Edit', async () => {
    api.getAuthMethods.mockRejectedValueOnce(new Error('boom'));
    renderPage([]);
    await screen.findByText(en.workspace.authentication.loadError);
    expect(screen.queryAllByRole('switch')).toHaveLength(0);
    expect(editButton()).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: en.action.tryAgain }));
    expect((await screen.findByRole('switch', { name: 'Password' })).getAttribute('aria-checked')).toBe('true');
    expect(editButton()).toBeTruthy();
  });

  it('with more than one step: says so and offers no Edit, since a save would write one step', async () => {
    renderPage([], [...ONE_STEP, { order: 2, allowedMethods: [{ type: 'otp' }] }]);
    await screen.findByText(en.workspace.authentication.multiStepNotice);
    expect(editButton()).toBeNull();
  });

  it('without email: OTP that is on can be turned off, and not on again', async () => {
    renderPage([], [{ order: 1, allowedMethods: [{ type: 'password' }, { type: 'otp' }] }], false);
    const otp = () => screen.getByRole('switch', { name: 'One-Time Password' });
    await screen.findByRole('switch', { name: 'One-Time Password' });
    fireEvent.click(editButton()!);
    fireEvent.click(otp());
    expect(otp().getAttribute('aria-checked')).toBe('false');
    fireEvent.click(otp());
    expect(otp().getAttribute('aria-checked')).toBe('false');
  });
});
