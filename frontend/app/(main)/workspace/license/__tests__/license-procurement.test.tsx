import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { SWRConfig } from 'swr';
import { AxiosError, AxiosHeaders } from 'axios';
import '@/lib/__tests__/test-i18n';

vi.mock('next/navigation', () => ({ useRouter: () => ({ replace: vi.fn() }) }));
vi.mock('@/lib/store/user-store', () => ({
  useUserStore: (selector: (s: { isAdmin: boolean; isProfileInitialized: boolean }) => unknown) =>
    selector({ isAdmin: true, isProfileInitialized: true }),
  selectIsAdmin: (s: { isAdmin: boolean }) => s.isAdmin,
  selectIsProfileInitialized: (s: { isProfileInitialized: boolean }) => s.isProfileInitialized,
}));
const addToast = vi.hoisted(() => vi.fn());
vi.mock('@/lib/store/toast-store', () => ({
  useToastStore: (selector: (s: { addToast: typeof addToast }) => unknown) => selector({ addToast }),
}));
vi.mock('@/lib/hooks/use-frontend-public-url', () => ({ useFrontendPublicUrl: () => 'https://search.example.test' }));
vi.mock('@/app/components/ui/lottie-loader', () => ({ LottieLoader: () => <div>loading</div> }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));

const api = vi.hoisted(() => ({
  getStatus: vi.fn(),
  install: vi.fn(),
  startTrial: vi.fn(),
  verifyTrial: vi.fn(),
  startEmailCheck: vi.fn(),
  verifyEmail: vi.fn(),
  developmentKey: vi.fn(),
  checkout: vi.fn(),
  pollCheckout: vi.fn(),
  reportReturned: vi.fn(),
  subscription: vi.fn(),
  changeSeats: vi.fn(),
  portal: vi.fn(),
  plans: vi.fn(),
}));
vi.mock('../api', async (importOriginal) => ({ ...(await importOriginal<typeof import('../api')>()), LicenseApi: api }));
const revalidate = vi.hoisted(() => vi.fn());
vi.mock('@/lib/api/swr-cache', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api/swr-cache')>()),
  revalidateSwrNamespace: revalidate,
}));

import LicensePage from '../page';
import { SWR_NS } from '@/lib/api/swr-cache';
import type { InstallResult, LicenseStatusView, LicenseView, SubscriptionView } from '../types';

const DAY = 24 * 60 * 60 * 1000;
const iso = (offsetDays: number) => new Date(Date.now() + offsetDays * DAY).toISOString();

const license = (over: Partial<LicenseView> = {}): LicenseView => ({
  licenseId: 'lic-1',
  licensee: 'Example Labs',
  type: 'trial',
  seats: 100,
  features: ['permissionSync'],
  url: null,
  notForProduction: false,
  startDate: iso(0),
  endDate: iso(14),
  graceEndsAt: iso(17),
  ...over,
});

const view = (over: Partial<LicenseStatusView> = {}): LicenseStatusView => ({
  status: 'none',
  license: null,
  upcoming: null,
  permissionSync: null,
  ignored: 0,
  hadDevelopmentKey: false,
  hadPurchasedKey: false,
  upgradeGrace: null,
  seatLimit: null,
  people: null,
  installId: null,
  ...over,
});

const installed = (type: string): InstallResult => ({
  installed: true,
  alreadyInstalled: false,
  status: view({ status: 'active', license: license({ type }), permissionSync: { allowed: true, until: iso(17) } }),
});

/** A refusal as apiClient rejects it, carrying the reason the backend relays. */
const refusal = (reasonCode: string | undefined, message = 'The site says no.', code = 'HTTP_BILLING_REFUSED') => {
  const response = {
    status: 409,
    statusText: 'Conflict',
    data: { error: { code, message, ...(reasonCode && { reasonCode }) } },
    headers: {},
    config: { headers: new AxiosHeaders() },
  };
  return { message, originalError: new AxiosError(message, '409', undefined, undefined, response) };
};

// A fresh SWR cache per render, so one test's prices never answer another's.
const renderPage = () =>
  render(
    <SWRConfig value={{ provider: () => new Map(), dedupingInterval: 0 }}>
      <Theme>
        <LicensePage />
      </Theme>
    </SWRConfig>,
  );
const type = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });
const click = (name: string) => fireEvent.click(screen.getByRole('button', { name }));

beforeEach(() => {
  window.history.replaceState(null, '', '/workspace/license');
  api.getStatus.mockResolvedValue(view());
  api.subscription.mockResolvedValue({ subscription: null, revoked: false, keyUpdated: false });
  api.plans.mockResolvedValue({
    plans: [
      { id: 'business_monthly', unitAmount: 2500, currency: 'usd' },
      { id: 'business_annual', unitAmount: 24000, currency: 'usd' },
    ],
    launchOffer: null,
  });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('License page: the 14-day trial', () => {
  it.each([
    ['a key in force', view({ status: 'active', license: license() })],
    ['an expired key', view({ status: 'expired', license: license({ endDate: iso(-20), graceEndsAt: iso(-17) }) })],
    ['a key dated ahead', view({ status: 'pending', upcoming: license({ startDate: iso(5) }) })],
    ['an installed key that does not count here', view({ ignored: 1 })],
  ])('is not offered with %s', async (_name, status) => {
    api.getStatus.mockResolvedValue(status);
    renderPage();
    await screen.findByText('Buy');
    expect(screen.queryByText('Start 14-day trial')).toBeNull();
  });

  it('asks for an email, then the code from it, then installs the trial key', async () => {
    api.startTrial.mockResolvedValue({ requestId: 'req_1', expiresAt: iso(0) });
    api.verifyTrial.mockResolvedValue(installed('trial'));
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Start 14-day trial' }));
    expect((screen.getByRole('button', { name: 'Send code' }) as HTMLButtonElement).disabled).toBe(true);
    type('Work email', ' admin@example.com ');
    click('Send code');
    await waitFor(() => expect(api.startTrial).toHaveBeenCalledWith('admin@example.com'));
    expect(await screen.findByText(/We sent a 6-digit code to admin@example.com/)).toBeTruthy();
    type('6-digit code', '12a3456');
    expect((screen.getByLabelText('6-digit code') as HTMLInputElement).value).toBe('123456');
    click('Verify and install');
    await waitFor(() => expect(api.verifyTrial).toHaveBeenCalledWith('req_1', '123456'));
    expect(await screen.findByText('Active')).toBeTruthy();
    expect(addToast).toHaveBeenCalledWith(expect.objectContaining({ title: 'Trial key installed' }));
    // The install now has a key: no second trial on offer.
    expect(screen.queryByText('Start 14-day trial')).toBeNull();
  });

  it.each([
    ['domain_used', /Your company has already had a trial/],
    ['email_used', /This email address has already had a trial/],
    ['install_used', /This installation has already had a trial/],
    ['install_licensed', /already has a license key/],
    ['unreachable', /couldn't be reached\. Try again in a few minutes/],
    ['no_address', /Set FRONTEND_PUBLIC_URL/],
  ])('words a %s refusal of the email plainly', async (reason, words) => {
    api.startTrial.mockRejectedValue(refusal(reason));
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Start 14-day trial' }));
    type('Work email', 'admin@example.com');
    click('Send code');
    expect((await screen.findByRole('alert')).textContent).toMatch(words);
  });

  it("keeps the site's sentence for a reason it does not word", async () => {
    api.startTrial.mockRejectedValue(refusal('some_new_reason', 'Words from the site.'));
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Start 14-day trial' }));
    type('Work email', 'admin@example.com');
    click('Send code');
    expect((await screen.findByRole('alert')).textContent).toBe('Words from the site.');
  });

  it('words a disposable address in the page language', async () => {
    api.startTrial.mockRejectedValue(refusal('disposable_email', 'English words from the site.'));
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Start 14-day trial' }));
    type('Work email', 'someone@mailinator.com');
    click('Send code');
    expect((await screen.findByRole('alert')).textContent).toMatch(/throwaway email addresses/);
  });

  it.each([
    ['wrong_code', /That code isn't right/],
    ['code_expired', /This code has expired/],
    ['too_many_tries', /Too many wrong codes/],
  ])('words a %s refusal of the code plainly', async (reason, words) => {
    api.startTrial.mockResolvedValue({ requestId: 'req_1', expiresAt: iso(0) });
    api.verifyTrial.mockRejectedValue(refusal(reason));
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Start 14-day trial' }));
    type('Work email', 'admin@example.com');
    click('Send code');
    await screen.findByLabelText('6-digit code');
    type('6-digit code', '000000');
    click('Verify and install');
    expect((await screen.findByRole('alert')).textContent).toMatch(words);
  });

  it('locks the email and Cancel while the code is sent, so the code screen names the address it went to', async () => {
    let answer: (value: unknown) => void = () => undefined;
    api.startTrial.mockReturnValue(new Promise((resolve) => (answer = resolve)));
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Start 14-day trial' }));
    type('Work email', 'first@example.com');
    click('Send code');
    await waitFor(() => expect(api.startTrial).toHaveBeenCalledWith('first@example.com'));
    expect((screen.getByLabelText('Work email') as HTMLInputElement).disabled).toBe(true);
    expect((screen.getByRole('button', { name: 'Cancel' }) as HTMLButtonElement).disabled).toBe(true);
    answer({ requestId: 'req_1', expiresAt: iso(0) });
    expect(await screen.findByText(/We sent a 6-digit code to first@example.com/)).toBeTruthy();
    expect((screen.getByRole('button', { name: 'Cancel' }) as HTMLButtonElement).disabled).toBe(false);
  });

  it('clears a refusal once the field it was about is changed', async () => {
    api.startTrial.mockRejectedValueOnce(refusal('disposable_email'));
    api.startTrial.mockResolvedValue({ requestId: 'req_1', expiresAt: iso(0) });
    api.verifyTrial.mockRejectedValue(refusal('wrong_code'));
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Start 14-day trial' }));
    type('Work email', 'someone@mailinator.com');
    click('Send code');
    await screen.findByRole('alert');
    type('Work email', 'admin@example.com');
    expect(screen.queryByRole('alert')).toBeNull();
    click('Send code');
    await screen.findByLabelText('6-digit code');
    type('6-digit code', '000000');
    click('Verify and install');
    await screen.findByRole('alert');
    type('6-digit code', '123456');
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('shows what the server has in force when two installs answer out of order', async () => {
    api.startTrial.mockResolvedValue({ requestId: 'req_1', expiresAt: iso(0) });
    let answerTrial: (value: InstallResult) => void = () => undefined;
    api.verifyTrial.mockReturnValue(new Promise((resolve) => (answerTrial = resolve)));
    api.install.mockResolvedValue(installed('pro'));
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Start 14-day trial' }));
    type('Work email', 'admin@example.com');
    click('Send code');
    await screen.findByLabelText('6-digit code');
    type('6-digit code', '123456');
    click('Verify and install');
    await waitFor(() => expect(api.verifyTrial).toHaveBeenCalled());
    // A paid key is pasted and answered while the trial's answer is still on its way.
    type('License key', JSON.stringify({ license: { licenseId: 'lic-paid' }, signature: 'sig' }));
    click('Install key');
    expect(await screen.findByText('Business')).toBeTruthy();
    api.getStatus.mockResolvedValue(installed('pro').status);
    answerTrial(installed('trial'));
    await waitFor(() => expect(api.getStatus).toHaveBeenCalledTimes(2));
    expect(await screen.findByText('Business')).toBeTruthy();
    expect(screen.queryByText('Trial')).toBeNull();
  });

  it('words a key that fails verification like a pasted one', async () => {
    api.startTrial.mockResolvedValue({ requestId: 'req_1', expiresAt: iso(0) });
    api.verifyTrial.mockRejectedValue(refusal(undefined, 'server words', 'HTTP_LICENSE_BAD_SIGNATURE'));
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Start 14-day trial' }));
    type('Work email', 'admin@example.com');
    click('Send code');
    await screen.findByLabelText('6-digit code');
    type('6-digit code', '123456');
    click('Verify and install');
    expect((await screen.findByRole('alert')).textContent).toMatch(/signature doesn't match/);
  });
});

describe('License page: the development key', () => {
  it('verifies the email, then installs the development key', async () => {
    api.startEmailCheck.mockResolvedValue({ requestId: 'req_2', expiresAt: iso(0) });
    api.verifyEmail.mockResolvedValue(undefined);
    api.developmentKey.mockResolvedValue(installed('development'));
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Get a free development key' }));
    type('Work email', 'dev@example.com');
    click('Send code');
    await waitFor(() => expect(api.startEmailCheck).toHaveBeenCalledWith('dev@example.com'));
    type('6-digit code', '654321');
    click('Verify and install');
    await waitFor(() => expect(api.verifyEmail).toHaveBeenCalledWith('req_2', '654321'));
    await waitFor(() => expect(api.developmentKey).toHaveBeenCalled());
    expect(addToast).toHaveBeenCalledWith(expect.objectContaining({ title: 'Development key installed' }));
  });

  it('is not offered once a development key was installed here, nor on an install that has had a bought key', async () => {
    // A development key is one-time; a paid install is a production install, so none there even once the purchase lapsed.
    for (const current of [
      view({ status: 'active', license: license({ type: 'development' }), hadDevelopmentKey: true }),
      view({ status: 'expired', license: license({ type: 'development' }), hadDevelopmentKey: true }),
      view({ status: 'expired', license: license({ type: 'pro' }), hadPurchasedKey: true }),
      view({ status: 'active', license: license({ type: 'pro' }), hadPurchasedKey: true }),
    ]) {
      api.subscription.mockResolvedValue({ subscription: null, revoked: false, keyUpdated: false });
      api.getStatus.mockResolvedValue(current);
      renderPage();
      await screen.findAllByText(/^(Subscription|Buy Business)$/);
      expect(screen.queryByRole('button', { name: 'Get a free development key' })).toBeNull();
      cleanup();
    }
    // A trial install that never paid still gets the offer.
    api.getStatus.mockResolvedValue(view({ status: 'active', license: license() }));
    renderPage();
    expect(await screen.findByRole('button', { name: 'Get a free development key' })).toBeTruthy();
  });

  it('words the refusal for an install that has paid', async () => {
    api.startEmailCheck.mockResolvedValue({ requestId: 'req_2', expiresAt: iso(0) });
    api.verifyEmail.mockResolvedValue(undefined);
    api.developmentKey.mockRejectedValue(refusal('paid_install'));
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Get a free development key' }));
    type('Work email', 'dev@example.com');
    click('Send code');
    await screen.findByLabelText('6-digit code');
    type('6-digit code', '654321');
    click('Verify and install');
    expect((await screen.findByRole('alert')).textContent).toMatch(/counts as a production installation/);
  });

  it('words a development key held elsewhere plainly', async () => {
    api.startEmailCheck.mockResolvedValue({ requestId: 'req_2', expiresAt: iso(0) });
    api.verifyEmail.mockResolvedValue(undefined);
    api.developmentKey.mockRejectedValue(refusal('development_used'));
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Get a free development key' }));
    type('Work email', 'dev@example.com');
    click('Send code');
    await screen.findByLabelText('6-digit code');
    type('6-digit code', '654321');
    click('Verify and install');
    expect((await screen.findByRole('alert')).textContent).toMatch(/already had a development key/);
  });
});

describe('License page: buying', () => {
  const originalLocation = window.location;
  afterEach(() => Object.defineProperty(window, 'location', { value: originalLocation, configurable: true }));

  it('keeps the order in view with its total while the email is confirmed, then sends the browser to payment', async () => {
    const assign = vi.fn();
    api.getStatus.mockResolvedValue(view({ status: 'active', license: license() }));
    api.startEmailCheck.mockResolvedValue({ requestId: 'req_3', expiresAt: iso(0) });
    api.verifyEmail.mockResolvedValue(undefined);
    api.checkout.mockResolvedValue({ url: 'https://pay.example.test/v1/checkouts/chk_1/redirect', launchOffer: false });
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Buy' }));
    type('Email for the receipt and the key', 'buyer@example.com');
    for (const value of ['', '0', '2.5', '1001']) {
      type('Number of users', value);
      expect((screen.getByRole('button', { name: 'Send code' }) as HTMLButtonElement).disabled).toBe(true);
    }
    type('Number of users', '10');
    expect(await screen.findByText('$240.00 per user a year × 10 = $2,400.00 a year')).toBeTruthy();
    fireEvent.click(screen.getByRole('radio', { name: 'Monthly' }));
    type('Number of users', '25');
    expect(screen.getByText('$25.00 per user a month × 25 = $625.00 a month')).toBeTruthy();
    expect(screen.queryByText(/Launch offer/)).toBeNull();
    Object.defineProperty(window, 'location', { value: { ...originalLocation, assign }, configurable: true });
    click('Send code');
    await waitFor(() => expect(api.startEmailCheck).toHaveBeenCalledWith('buyer@example.com'));
    // The order is still on screen beside the code.
    expect(screen.getByLabelText('Number of users')).toBeTruthy();
    expect(screen.getByText('$25.00 per user a month × 25 = $625.00 a month')).toBeTruthy();
    type('6-digit code', '111222');
    click('Continue to payment');
    await waitFor(() => expect(assign).toHaveBeenCalledWith('https://pay.example.test/v1/checkouts/chk_1/redirect'));
    expect(api.verifyEmail).toHaveBeenCalledWith('req_3', '111222');
    expect(api.checkout).toHaveBeenCalledWith('business_monthly', 25);
  });

  it('shows the launch offer and the discounted first year while it runs', async () => {
    api.plans.mockResolvedValue({
      plans: [{ id: 'business_annual', unitAmount: 24000, currency: 'usd' }],
      // Far off, so the fetcher's expiry check never drops it during a real run.
      launchOffer: { percentOff: 30, endsAt: '2099-03-31T23:59:59.000Z' },
    });
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Buy' }));
    expect(
      await screen.findByText(/Launch offer: 30% off the first 12 months of a first purchase, until March 31, 2099\./),
    ).toBeTruthy();
    type('Number of users', '10');
    expect(await screen.findByText(/Your first year: \$1,680\.00\./)).toBeTruthy();
  });

  it('shows an install that has paid before the full price only: the offer is for a first purchase', async () => {
    api.getStatus.mockResolvedValue(
      view({ status: 'expired', license: license({ type: 'pro' }), hadPurchasedKey: true }),
    );
    api.subscription.mockResolvedValue({ subscription: null, revoked: false, keyUpdated: false });
    api.plans.mockResolvedValue({
      plans: [{ id: 'business_annual', unitAmount: 24000, currency: 'usd' }],
      launchOffer: { percentOff: 30, endsAt: '2099-03-31T23:59:59.000Z' },
    });
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Buy' }));
    type('Number of users', '10');
    expect(await screen.findByText('$240.00 per user a year × 10 = $2,400.00 a year')).toBeTruthy();
    expect(screen.queryByText(/Launch offer|Your first year/)).toBeNull();
  });

  it('still sells without prices: Stripe shows the amount', async () => {
    api.plans.mockRejectedValue(new Error('billing down'));
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Buy' }));
    type('Number of users', '10');
    type('Email for the receipt and the key', 'buyer@example.com');
    await waitFor(() => expect(api.plans).toHaveBeenCalled());
    expect(screen.queryByText(/per user a/)).toBeNull();
    expect((screen.getByRole('button', { name: 'Send code' }) as HTMLButtonElement).disabled).toBe(false);
  });

  it('says that the server has no web address when the form opens, and sends no code', async () => {
    api.plans.mockRejectedValue(refusal('no_address'));
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Buy' }));
    expect((await screen.findByRole('alert')).textContent).toMatch(/Set FRONTEND_PUBLIC_URL/);
    type('Number of users', '10');
    type('Email for the receipt and the key', 'buyer@example.com');
    expect((screen.getByRole('button', { name: 'Send code' }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('frees the payment button when Back brings the page out of the browser cache', async () => {
    const assign = vi.fn();
    api.startEmailCheck.mockResolvedValue({ requestId: 'req_3', expiresAt: iso(0) });
    api.verifyEmail.mockResolvedValue(undefined);
    api.checkout.mockResolvedValue({ url: 'https://pay.example.test/v1/checkouts/chk_1/redirect', launchOffer: false });
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Buy' }));
    type('Number of users', '10');
    type('Email for the receipt and the key', 'buyer@example.com');
    click('Send code');
    await screen.findByLabelText('6-digit code');
    Object.defineProperty(window, 'location', { value: { ...originalLocation, assign }, configurable: true });
    type('6-digit code', '111222');
    click('Continue to payment');
    await waitFor(() => expect(assign).toHaveBeenCalled());
    window.dispatchEvent(Object.assign(new Event('pageshow'), { persisted: true }));
    // The code was used: ask for a new one, with the address and the order kept.
    const send = await screen.findByRole('button', { name: 'Send code' });
    expect((send as HTMLButtonElement).disabled).toBe(false);
    expect((screen.getByLabelText('Email for the receipt and the key') as HTMLInputElement).value).toBe('buyer@example.com');
    expect((screen.getByLabelText('Number of users') as HTMLInputElement).value).toBe('10');
  });

  it('is hidden while a bought key runs or may still renew, and back in its grace once the subscription ended', async () => {
    const grace = view({ status: 'grace', license: license({ type: 'pro' }) });
    const sub = (status: string): SubscriptionView => ({
      status,
      plan: 'business_annual',
      seats: 10,
      currentPeriodEnd: iso(-1),
      cancelAtPeriodEnd: false,
      renewalSeats: null,
      unpaidSeats: null,
      licenseExpiresAt: iso(-1),
    });
    const cases: [LicenseStatusView, SubscriptionView | null, boolean][] = [
      [view({ status: 'active', license: license({ type: 'pro' }) }), null, false],
      [grace, sub('active'), false],
      [grace, sub('past_due'), false],
      [grace, sub('canceled'), true],
      [grace, null, true],
    ];
    for (const [status, subscription, shown] of cases) {
      api.getStatus.mockResolvedValue(status);
      api.subscription.mockResolvedValue({ subscription, revoked: false, keyUpdated: false });
      renderPage();
      await waitFor(() => expect(api.subscription).toHaveBeenCalled());
      await screen.findByText('Subscription');
      if (shown) expect(await screen.findByRole('button', { name: 'Buy' })).toBeTruthy();
      else expect(screen.queryByRole('button', { name: 'Buy' })).toBeNull();
      cleanup();
      api.subscription.mockClear();
    }
  });

  it('says who to write to for a key not billed through Stripe, and offers Buy only in its grace', async () => {
    for (const [status, named] of [
      ['active', false],
      ['active', true],
      ['grace', true],
    ] as const) {
      // Billing is asked only about a key that names an install.
      if (named) api.subscription.mockRejectedValue(refusal('license_not_found'));
      else api.subscription.mockResolvedValue({ subscription: null, revoked: false, keyUpdated: false });
      api.getStatus.mockResolvedValue(view({ status, license: license({ type: 'pro' }) }));
      renderPage();
      expect(await screen.findByText(/isn't billed through Stripe.*sales@pipeshub\.com/)).toBeTruthy();
      expect(screen.queryByText(/try again later/)).toBeNull();
      if (status === 'grace') expect(await screen.findByRole('button', { name: 'Buy' })).toBeTruthy();
      else expect(screen.queryByRole('button', { name: 'Buy' })).toBeNull();
      cleanup();
    }
  });

  it("keeps Buy hidden for a new key whose subscription can't be read, after the old key's subscription ended", async () => {
    const graceOf = (licenseId: string) => view({ status: 'grace', license: license({ type: 'pro', licenseId }) });
    api.getStatus.mockResolvedValue(graceOf('lic-1'));
    api.subscription.mockResolvedValue({ subscription: null, revoked: false, keyUpdated: false });
    renderPage();
    expect(await screen.findByRole('button', { name: 'Buy' })).toBeTruthy();
    // Another bought key, also in its grace; its subscription read fails, so whether it ended is unknown.
    api.subscription.mockRejectedValue(new Error('billing down'));
    api.install.mockResolvedValue({ installed: true, alreadyInstalled: false, status: graceOf('lic-2') });
    api.getStatus.mockResolvedValue(graceOf('lic-2'));
    type('License key', JSON.stringify({ license: { licenseId: 'lic-2' }, signature: 'sig' }));
    click('Install key');
    await waitFor(() => expect(api.subscription).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Buy' })).toBeNull());
  });

  it('locks the order while the checkout opens, so the order sent is the one on screen', async () => {
    let verified: () => void = () => undefined;
    api.startEmailCheck.mockResolvedValue({ requestId: 'req_3', expiresAt: iso(0) });
    api.verifyEmail.mockReturnValue(new Promise<void>((resolve) => (verified = resolve)));
    api.checkout.mockRejectedValue(refusal('too_many_checkouts'));
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Buy' }));
    type('Number of users', '10');
    type('Email for the receipt and the key', 'buyer@example.com');
    click('Send code');
    await screen.findByLabelText('6-digit code');
    type('6-digit code', '111222');
    click('Continue to payment');
    await waitFor(() => expect((screen.getByLabelText('Number of users') as HTMLInputElement).disabled).toBe(true));
    verified();
    // A refusal unlocks it again.
    await screen.findByRole('alert');
    expect((screen.getByLabelText('Number of users') as HTMLInputElement).disabled).toBe(false);
  });

  it('hides an offer whose end has passed while the page was open', async () => {
    api.plans.mockResolvedValue({
      plans: [{ id: 'business_annual', unitAmount: 24000, currency: 'usd' }],
      launchOffer: { percentOff: 30, endsAt: iso(-1) },
    });
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Buy' }));
    type('Number of users', '10');
    await screen.findByText('$240.00 per user a year × 10 = $2,400.00 a year');
    expect(screen.queryByText(/Launch offer/)).toBeNull();
  });

  it('keeps an unsent trial code on Back from another page: only the flow that left asks for a new one', async () => {
    api.getStatus.mockResolvedValue(view());
    api.startTrial.mockResolvedValue({ requestId: 'req_1', expiresAt: iso(0) });
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Start 14-day trial' }));
    type('Work email', 'admin@example.com');
    click('Send code');
    await screen.findByLabelText('6-digit code');
    type('6-digit code', '123');
    window.dispatchEvent(Object.assign(new Event('pageshow'), { persisted: true }));
    expect((screen.getByLabelText('6-digit code') as HTMLInputElement).value).toBe('123');
  });

  it('says how many users are needed at least before it asks for an email', async () => {
    api.getStatus.mockResolvedValue(view({ people: 10 }));
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Buy' }));
    // The form starts at that number, with its price.
    expect((screen.getByLabelText('Number of users') as HTMLInputElement).value).toBe('10');
    type('Email for the receipt and the key', 'ada@example.com');
    type('Number of users', '9');
    expect(screen.getByText(/Minimum number of users: 10\. That many people already hold a seat/)).toBeTruthy();
    const send = screen.getByRole('button', { name: 'Send code' }) as HTMLButtonElement;
    expect(send.disabled).toBe(true);
    type('Number of users', '10');
    expect(screen.queryByText(/Minimum number of users/)).toBeNull();
    expect(send.disabled).toBe(false);
    // Enter does what the button does.
    api.startEmailCheck.mockResolvedValue({ requestId: 'r1', expiresAt: iso(0.01) });
    fireEvent.submit(send.closest('form') as HTMLFormElement);
    expect(await screen.findByText(/6-digit code to ada@example\.com/)).toBeTruthy();
    expect(document.activeElement).toBe(screen.getByPlaceholderText('000000'));
  });

  it.each([
    ['starts at the number of users once it is known', null, '10'],
    ['keeps a number the admin typed before that', '12', '12'],
  ])('%s', async (_name, typed, shown) => {
    // Not counted when the page opened, counted by the time the trial key is in.
    const { status, ...trial } = installed('trial');
    api.startTrial.mockResolvedValue({ requestId: 'req_1', expiresAt: iso(0) });
    api.verifyTrial.mockResolvedValue({ ...trial, status: { ...status, people: 10 } });
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Buy' }));
    const seats = () => (screen.getByLabelText('Number of users') as HTMLInputElement).value;
    expect(seats()).toBe('');
    if (typed) type('Number of users', typed);
    click('Start 14-day trial');
    type('Work email', 'admin@example.com');
    // The first of the two on the page: the trial's, above the buy form's.
    fireEvent.click(screen.getAllByRole('button', { name: 'Send code' })[0]);
    fireEvent.change(await screen.findByLabelText('6-digit code'), { target: { value: '123456' } });
    click('Verify and install');
    await screen.findByText('Active');
    expect(seats()).toBe(shown);
  });

  it('words a refused purchase plainly', async () => {
    api.startEmailCheck.mockResolvedValue({ requestId: 'req_3', expiresAt: iso(0) });
    api.verifyEmail.mockResolvedValue(undefined);
    api.checkout.mockRejectedValue(refusal('too_many_checkouts'));
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Buy' }));
    type('Number of users', '10');
    type('Email for the receipt and the key', 'buyer@example.com');
    click('Send code');
    await screen.findByLabelText('6-digit code');
    type('6-digit code', '111222');
    click('Continue to payment');
    expect((await screen.findByRole('alert')).textContent).toMatch(/Too many purchases were started/);
  });
});

describe('License page: the return from Stripe', () => {
  const arrive = (query: string) => window.history.replaceState(null, '', `/workspace/license${query}`);

  it('polls until paid, installs the key, then clears the query', async () => {
    arrive('?checkout_id=chk_1&result=success');
    api.pollCheckout.mockResolvedValue({ checkout: 'paid', emailedTo: 'b***@example.com', ...installed('pro') });
    api.subscription.mockResolvedValue({ subscription: null, revoked: false, keyUpdated: false });
    renderPage();
    await waitFor(() => expect(api.pollCheckout).toHaveBeenCalledWith('chk_1'));
    expect(await screen.findByText('Active')).toBeTruthy();
    expect(addToast).toHaveBeenCalledWith(expect.objectContaining({ title: expect.stringMatching(/Thank you/) }));
    expect(window.location.search).toBe('');
    expect(api.pollCheckout).toHaveBeenCalledTimes(1);
  });

  it('keeps polling while the checkout is open, then says the key will also arrive by email', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      arrive('?checkout_id=chk_1&result=success');
      api.pollCheckout.mockResolvedValue({ checkout: 'open', emailedTo: null });
      renderPage();
      await waitFor(() => expect(api.pollCheckout).toHaveBeenCalledTimes(1));
      await vi.advanceTimersByTimeAsync(3000 * 40);
      expect(await screen.findByText(/Waiting for payment. The key will also arrive by email/)).toBeTruthy();
      expect(api.pollCheckout).toHaveBeenCalledTimes(40);
      // The query stays, so a reload polls again.
      expect(window.location.search).toBe('?checkout_id=chk_1&result=success');
      api.pollCheckout.mockResolvedValue({ checkout: 'paid', emailedTo: null, ...installed('pro') });
      api.subscription.mockResolvedValue({ subscription: null, revoked: false, keyUpdated: false });
      click('Check again');
      expect(await screen.findByText('Active')).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });

  it.each([
    ['expired', /didn't go through, or its link expired/],
    ['failed', /didn't go through, or its link expired/],
    ['refunded', /was refunded/],
  ])('says so when the checkout ended %s', async (status, words) => {
    arrive('?checkout_id=chk_1&result=success');
    api.pollCheckout.mockResolvedValue({ checkout: status, emailedTo: null });
    renderPage();
    expect((await screen.findByRole('status')).textContent).toMatch(words);
  });

  it('a failed poll keeps the return address and offers Check again', async () => {
    arrive('?checkout_id=chk_1&result=success');
    api.pollCheckout.mockRejectedValueOnce(refusal('unreachable'));
    renderPage();
    expect((await screen.findByRole('alert')).textContent).toMatch(/couldn't be reached/);
    expect(window.location.search).toBe('?checkout_id=chk_1&result=success');
    api.pollCheckout.mockResolvedValueOnce({ checkout: 'paid', emailedTo: null, ...installed('pro') });
    api.subscription.mockResolvedValue({ subscription: null, revoked: false, keyUpdated: false });
    click('Check again');
    expect(await screen.findByText('Active')).toBeTruthy();
    expect(api.pollCheckout).toHaveBeenNthCalledWith(2, 'chk_1');
  });

  it('a cancelled payment is reported, says nothing was charged and polls nothing', async () => {
    arrive('?checkout_id=chk_1&result=cancel');
    api.reportReturned.mockResolvedValue(undefined);
    renderPage();
    expect(await screen.findByText('Payment cancelled. Nothing was charged.')).toBeTruthy();
    expect(api.reportReturned).toHaveBeenCalledWith('chk_1');
    expect(api.pollCheckout).not.toHaveBeenCalled();
  });

  it('polls nothing on an ordinary visit', async () => {
    renderPage();
    await screen.findByText('Buy');
    expect(api.pollCheckout).not.toHaveBeenCalled();
  });
});

describe('License page: the subscription', () => {
  const originalLocation = window.location;
  afterEach(() => Object.defineProperty(window, 'location', { value: originalLocation, configurable: true }));
  const sub = (over: Partial<SubscriptionView> = {}): SubscriptionView => ({
    status: 'active',
    plan: 'business_annual',
    seats: 25,
    currentPeriodEnd: '2027-11-28T10:00:00.000Z',
    cancelAtPeriodEnd: false,
    renewalSeats: null,
    unpaidSeats: null,
    licenseExpiresAt: iso(30),
    ...over,
  });
  beforeEach(() => api.getStatus.mockResolvedValue(view({ status: 'active', license: license({ type: 'pro', seats: 25 }) })));

  it('says when it renews, or when a cancelled one ends', async () => {
    api.subscription.mockResolvedValue({ subscription: sub(), revoked: false, keyUpdated: false });
    renderPage();
    expect(await screen.findByText('Renews on November 28, 2027')).toBeTruthy();
    expect(screen.getByText('Users: 25, billed Yearly')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Buy' })).toBeNull();
    cleanup();
    api.subscription.mockResolvedValue({ subscription: sub({ cancelAtPeriodEnd: true }), revoked: false, keyUpdated: false });
    renderPage();
    expect(await screen.findByText('Cancelled, ends on November 28, 2027')).toBeTruthy();
  });

  it('changes the seats and installs the new key', async () => {
    api.subscription.mockResolvedValue({ subscription: sub(), revoked: false, keyUpdated: false });
    api.changeSeats.mockResolvedValue({ subscription: sub({ seats: 30 }), ...installed('pro') });
    renderPage();
    await screen.findByText(/Renews on/);
    expect((screen.getByRole('button', { name: 'Change seats' }) as HTMLButtonElement).disabled).toBe(true);
    type('Number of users', '30');
    // More seats are charged at once: nothing happens until that is confirmed.
    click('Change seats');
    const dialog = await screen.findByRole('alertdialog', { name: 'Change the number of users to 30?' });
    expect(dialog.textContent).toMatch(/Users you pay for today: 25\..*charged to your saved payment method now/);
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
    expect(api.changeSeats).not.toHaveBeenCalled();
    click('Change seats');
    click('Change and pay');
    await waitFor(() => expect(api.changeSeats).toHaveBeenCalledWith(30, 25));
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
    expect(addToast).toHaveBeenCalledWith(expect.objectContaining({ title: 'Seats changed.' }));
  });

  it('keeps the link of a newer charge when a check for the earlier one answers late', async () => {
    const reads = (seats: number, keyUpdated = false, unpaid = 0) => ({
      subscription: sub({
        seats,
        unpaidSeats: unpaid ? { seats: unpaid, paymentUrl: `https://invoice.stripe.test/i/${unpaid}` } : null,
      }),
      revoked: false,
      keyUpdated,
    });
    const askFor = async (seats: string, url: string) => {
      api.changeSeats.mockResolvedValueOnce({ paymentUrl: url });
      type('Number of users', seats);
      click('Change seats');
      click('Change and pay');
      await waitFor(() => expect(screen.getByRole('link', { name: 'Finish payment' }).getAttribute('href')).toBe(url));
    };
    api.subscription.mockResolvedValueOnce(reads(25));
    renderPage();
    await screen.findByText(/Renews on/);
    await askFor('30', 'https://invoice.stripe.test/i/30');

    // Two returns to the tab at once: the quicker one finds 30 paid and opens the panel anew.
    let answerLate = (_: unknown) => {};
    api.subscription.mockReturnValueOnce(new Promise((resolve) => (answerLate = resolve)));
    api.subscription.mockResolvedValueOnce(reads(30, true)).mockResolvedValue(reads(30));
    api.getStatus.mockResolvedValue(
      view({ status: 'active', license: license({ type: 'pro', seats: 30, licenseId: 'lic_30' }) }),
    );
    window.dispatchEvent(new Event('focus'));
    window.dispatchEvent(new Event('focus'));
    await waitFor(() => expect(api.subscription).toHaveBeenCalledTimes(4));
    await screen.findByText('Users: 30, billed Yearly');
    expect(screen.queryByRole('link', { name: 'Finish payment' })).toBeNull();

    await askFor('35', 'https://invoice.stripe.test/i/35');
    await act(async () => answerLate(reads(30)));
    expect(screen.getByRole('link', { name: 'Finish payment' }).getAttribute('href')).toBe('https://invoice.stripe.test/i/35');

    // On the same panel, an older answer does not bring the old seats back either, but a key it installed is shown.
    api.subscription.mockReset();
    api.subscription.mockReturnValueOnce(new Promise((resolve) => (answerLate = resolve)));
    api.subscription.mockResolvedValueOnce(reads(35));
    window.dispatchEvent(new Event('focus'));
    window.dispatchEvent(new Event('focus'));
    await screen.findByText('Users: 35, billed Yearly');
    const loads = api.getStatus.mock.calls.length;
    await act(async () => answerLate(reads(30, true)));
    expect(screen.getByText('Users: 35, billed Yearly')).toBeTruthy();
    expect(api.getStatus.mock.calls.length).toBe(loads + 1);

    // Nor does the only check that runs take the link of a charge confirmed while it was on its way: the admin left
    // for another tab with the confirmation open.
    await askFor('40', 'https://invoice.stripe.test/i/40');
    api.changeSeats.mockResolvedValueOnce({ paymentUrl: 'https://invoice.stripe.test/i/45' });
    type('Number of users', '45');
    click('Change seats');
    await screen.findByRole('alertdialog', { name: 'Change the number of users to 45?' });
    api.subscription.mockReturnValueOnce(new Promise((resolve) => (answerLate = resolve)));
    window.dispatchEvent(new Event('focus'));
    click('Change and pay');
    const link = () => screen.getByRole('link', { name: 'Finish payment' }).getAttribute('href');
    await waitFor(() => expect(link()).toBe('https://invoice.stripe.test/i/45'));
    await act(async () => answerLate(reads(40)));
    expect(link()).toBe('https://invoice.stripe.test/i/45');
    api.subscription.mockResolvedValueOnce(reads(40, false, 45));
    window.dispatchEvent(new Event('focus'));
    await screen.findByText('Users: 40, billed Yearly');
    expect(link()).toBe('https://invoice.stripe.test/i/45');

    // Of two checks on their way, the earlier one to answer does not free the buttons: the later one is still reading.
    let answerNext = (_: unknown) => {};
    api.subscription.mockReturnValueOnce(new Promise((resolve) => (answerLate = resolve)));
    api.subscription.mockReturnValueOnce(new Promise((resolve) => (answerNext = resolve)));
    window.dispatchEvent(new Event('focus'));
    window.dispatchEvent(new Event('focus'));
    const again = () => screen.getByRole('button', { name: 'Check again' }) as HTMLButtonElement;
    await act(async () => answerLate(reads(40, false, 45)));
    expect(again().disabled).toBe(true);
    await act(async () => answerNext(reads(40, false, 45)));
    expect(again().disabled).toBe(false);

    // Nor does a check that starts and ends during a seat change let it be confirmed a second time.
    let answerChange = (_: unknown) => {};
    api.changeSeats.mockReset();
    api.changeSeats.mockReturnValueOnce(new Promise((resolve) => (answerChange = resolve)));
    type('Number of users', '50');
    click('Change seats');
    click('Change and pay');
    const charging = (await screen.findByRole('button', { name: /Charging…/ })) as HTMLButtonElement;
    api.subscription.mockResolvedValueOnce(reads(40, false, 45));
    await act(async () => void window.dispatchEvent(new Event('focus')));
    expect(charging.disabled).toBe(true);
    expect(screen.queryByRole('button', { name: 'Change and pay' })).toBeNull();
    await act(async () => answerChange({ paymentUrl: 'https://invoice.stripe.test/i/50' }));
    expect(link()).toBe('https://invoice.stripe.test/i/50');
  });

  it('offers the page to finish an unpaid charge on, and shows the new count when the admin comes back', async () => {
    api.subscription.mockResolvedValue({ subscription: sub(), revoked: false, keyUpdated: false });
    api.changeSeats.mockResolvedValue({ paymentUrl: 'https://invoice.stripe.test/i/1' });
    renderPage();
    await screen.findByText(/Renews on/);
    type('Number of users', '30');
    click('Change seats');
    click('Change and pay');
    const notice = await screen.findByRole('alert');
    expect(notice.textContent).toMatch(/payment for 30 users isn't finished, so nothing has changed yet/);
    const link = within(notice).getByRole('link', { name: 'Finish payment' });
    expect(link.getAttribute('href')).toBe('https://invoice.stripe.test/i/1');
    expect(link.getAttribute('target')).toBe('_blank');
    expect(addToast).not.toHaveBeenCalled();
    expect(screen.queryByRole('alertdialog')).toBeNull();

    // Not paid yet: the notice stays.
    const unpaidSeats = { seats: 30, paymentUrl: 'https://invoice.stripe.test/i/1' };
    api.subscription.mockResolvedValue({ subscription: sub({ unpaidSeats }), revoked: false, keyUpdated: false });
    click('Check again');
    await waitFor(() => expect(api.subscription).toHaveBeenCalledTimes(2));
    expect(screen.getByRole('alert')).toBeTruthy();

    // A change that never got through leaves the first charge to finish.
    const free = () =>
      waitFor(() => expect((screen.getByRole('button', { name: 'Check again' }) as HTMLButtonElement).disabled).toBe(false));
    await free();
    api.changeSeats.mockRejectedValueOnce(refusal('unreachable'));
    click('Change seats');
    click('Change and pay');
    await waitFor(() => expect(screen.getAllByRole('alert')).toHaveLength(2));
    expect(screen.getByRole('link', { name: 'Finish payment' })).toBeTruthy();

    // Nor does a day's fresh key for the seats paid so far, which opens the panel anew.
    api.subscription.mockResolvedValueOnce({ subscription: sub({ unpaidSeats }), revoked: false, keyUpdated: true });
    api.getStatus.mockResolvedValue(
      view({ status: 'active', license: license({ type: 'pro', seats: 25, licenseId: 'lic_fresh' }) }),
    );
    await free();
    click('Check again');
    // Opened, checked twice, and opened anew.
    await waitFor(() => expect(api.subscription).toHaveBeenCalledTimes(4));
    expect((await screen.findByRole('link', { name: 'Finish payment' })).getAttribute('href')).toBe('https://invoice.stripe.test/i/1');

    // Paid in the other tab: coming back is enough, also when somebody else's visit installed the new key.
    api.subscription.mockResolvedValue({ subscription: sub({ seats: 30 }), revoked: false, keyUpdated: false });
    api.getStatus.mockResolvedValue(
      view({
        status: 'active',
        license: license({ type: 'pro', seats: 30, licenseId: 'lic_more' }),
        seatLimit: { used: 12, refusing: false },
      }),
    );
    await free();
    window.dispatchEvent(new Event('focus'));
    expect(await screen.findByText('Users: 30, billed Yearly')).toBeTruthy();
    expect(await screen.findByText('12 of 30 in use')).toBeTruthy();
    await waitFor(() => expect(screen.queryByRole('alert')).toBeNull());
  });

  it('says when fewer seats start, and lets the admin take the decrease back', async () => {
    api.subscription.mockResolvedValue({ subscription: sub(), revoked: false, keyUpdated: false });
    api.changeSeats.mockResolvedValue({ subscription: sub({ renewalSeats: 10 }), ...installed('pro') });
    renderPage();
    await screen.findByText(/Renews on/);
    expect(screen.getByText(/Fewer users: starts at the next renewal, with no credit/)).toBeTruthy();
    type('Number of users', '10');
    click('Change seats');
    const goesDown = 'The number of users goes down to 10 on November 28, 2027. Until then you keep the seats you paid for.';
    expect(await screen.findByText(goesDown)).toBeTruthy();
    expect(addToast).toHaveBeenCalledWith(expect.objectContaining({ title: goesDown }));
    expect(screen.getByText('Users: 25, billed Yearly')).toBeTruthy();

    api.changeSeats.mockResolvedValue({ subscription: sub(), ...installed('pro') });
    type('Number of users', '25');
    click('Change seats');
    await waitFor(() => expect(api.changeSeats).toHaveBeenLastCalledWith(25, 25));
    await waitFor(() => expect(screen.queryByText(goesDown)).toBeNull());
  });

  it('shows the seats in use, and warns when the count waiting for renewal is too low for them', async () => {
    api.getStatus.mockResolvedValue(
      view({ status: 'active', license: license({ type: 'pro', seats: 25 }), seatLimit: { used: 12, refusing: false } }),
    );
    const warning = /12 people hold a seat now, but only 10 are covered from November 28, 2027/;
    api.subscription.mockResolvedValue({ subscription: sub({ renewalSeats: 10 }), revoked: false, keyUpdated: false });
    renderPage();
    expect(await screen.findByText('12 of 25 in use')).toBeTruthy();
    expect(await screen.findByText(warning)).toBeTruthy();
    cleanup();
    api.subscription.mockResolvedValue({ subscription: sub({ renewalSeats: 12 }), revoked: false, keyUpdated: false });
    renderPage();
    await screen.findByText(/goes down to 12/);
    expect(screen.queryByText(/people hold a seat now/)).toBeNull();
  });

  it('takes no lower count on a cancelled subscription, and says why', async () => {
    api.subscription.mockResolvedValue({
      subscription: sub({ cancelAtPeriodEnd: true, renewalSeats: 10 }),
      revoked: false,
      keyUpdated: false,
    });
    renderPage();
    expect(await screen.findByText(/there is no renewal for a lower number to start at/)).toBeTruthy();
    const field = screen.getByLabelText('Number of users') as HTMLInputElement;
    const button = () => screen.getByRole('button', { name: 'Change seats' }) as HTMLButtonElement;
    expect(field.value).toBe('25');
    type('Number of users', '20');
    expect(button().disabled).toBe(true);
    type('Number of users', '30');
    expect(button().disabled).toBe(false);
  });

  it('points to sales above the seats sold here', async () => {
    api.subscription.mockResolvedValue({ subscription: sub(), revoked: false, keyUpdated: false });
    renderPage();
    await screen.findByText(/Renews on/);
    type('Number of users', '1001');
    expect(screen.getByText('For more than 1,000 users, email sales@pipeshub.com.')).toBeTruthy();
  });

  it('shows the count paid for now, and asks again, when it changed since the page was opened', async () => {
    api.subscription.mockResolvedValueOnce({ subscription: sub(), revoked: false, keyUpdated: false });
    api.subscription.mockResolvedValue({ subscription: sub({ seats: 5 }), revoked: false, keyUpdated: false });
    api.changeSeats.mockRejectedValueOnce(refusal('paid_seats_changed'));
    api.changeSeats.mockResolvedValue({ subscription: sub({ seats: 10 }), ...installed('pro') });
    renderPage();
    await screen.findByText(/Renews on/);
    type('Number of users', '10');
    click('Change seats');
    expect((await screen.findByRole('alert')).textContent).toMatch(/has changed since you opened this page/);
    expect(api.changeSeats).toHaveBeenLastCalledWith(10, 25);
    expect(await screen.findByText('Users: 5, billed Yearly')).toBeTruthy();
    // What looked like fewer users is more, so it is a charge to confirm.
    click('Change seats');
    expect((await screen.findByRole('alertdialog')).textContent).toMatch(/Users you pay for today: 5\./);
    click('Change and pay');
    await waitFor(() => expect(api.changeSeats).toHaveBeenLastCalledWith(10, 5));
  });

  it('keeps the refusal and the count asked for when the re-read installs the newer key', async () => {
    api.subscription.mockResolvedValueOnce({ subscription: sub(), revoked: false, keyUpdated: false });
    api.subscription.mockResolvedValueOnce({ subscription: sub({ seats: 5 }), revoked: false, keyUpdated: true });
    api.subscription.mockResolvedValue({ subscription: sub({ seats: 5 }), revoked: false, keyUpdated: false });
    api.changeSeats.mockRejectedValueOnce(refusal('paid_seats_changed'));
    renderPage();
    await screen.findByText(/Renews on/);
    api.getStatus.mockResolvedValue(
      view({ status: 'active', license: license({ type: 'pro', seats: 5, licenseId: 'lic_renewed' }) }),
    );
    type('Number of users', '10');
    click('Change seats');
    // The newer key opens the panel anew, which reads the subscription a third time.
    await waitFor(() => expect(api.subscription).toHaveBeenCalledTimes(3));
    expect(revalidate).toHaveBeenCalledWith(SWR_NS.licenseStatus);
    expect(await screen.findByText('Users: 5, billed Yearly')).toBeTruthy();
    expect(screen.getByRole('alert').textContent).toMatch(/has changed since you opened this page/);
    expect((screen.getByLabelText('Number of users') as HTMLInputElement).value).toBe('10');
  });

  it('drops the load failure once a later re-read works', async () => {
    api.subscription.mockResolvedValueOnce({ subscription: sub(), revoked: false, keyUpdated: false });
    api.subscription.mockRejectedValueOnce(refusal('unreachable'));
    api.subscription.mockResolvedValue({ subscription: sub({ seats: 5 }), revoked: false, keyUpdated: false });
    api.changeSeats.mockRejectedValue(refusal('paid_seats_changed'));
    renderPage();
    await screen.findByText(/Renews on/);
    type('Number of users', '10');
    click('Change seats');
    await waitFor(() => expect(screen.getAllByRole('alert')).toHaveLength(2));
    click('Change seats');
    expect(await screen.findByText('Users: 5, billed Yearly')).toBeTruthy();
    expect(screen.getAllByRole('alert')).toHaveLength(1);
    expect(screen.getByRole('alert').textContent).toMatch(/has changed since you opened this page/);
  });

  it('offers Buy again when the re-read finds the subscription ended', async () => {
    api.getStatus.mockResolvedValue(view({ status: 'grace', license: license({ type: 'pro', seats: 25 }) }));
    api.subscription.mockResolvedValueOnce({ subscription: sub(), revoked: false, keyUpdated: false });
    api.subscription.mockResolvedValue({ subscription: sub({ status: 'canceled' }), revoked: false, keyUpdated: false });
    api.changeSeats.mockRejectedValueOnce(refusal('paid_seats_changed'));
    renderPage();
    await screen.findByText(/Renews on/);
    expect(screen.queryByRole('button', { name: 'Buy' })).toBeNull();
    type('Number of users', '10');
    click('Change seats');
    expect(await screen.findByRole('button', { name: 'Buy' })).toBeTruthy();
  });

  it('shows a subscription cancelled for non-payment as ended, with no renewal and no seats to change', async () => {
    api.subscription.mockResolvedValue({
      subscription: sub({ status: 'canceled', currentPeriodEnd: iso(60) }),
      revoked: false,
      keyUpdated: false,
    });
    renderPage();
    expect(await screen.findByText(/This subscription has ended.*The key here works until/)).toBeTruthy();
    const nothingToChange = () => {
      expect(screen.queryByText(/Renews on|Users: \d+, billed/)).toBeNull();
      expect(screen.queryByRole('button', { name: 'Change seats' })).toBeNull();
      // Its invoices are still there to see.
      expect(screen.getByRole('button', { name: 'Manage subscription' })).toBeTruthy();
    };
    nothingToChange();
    expect(screen.queryByRole('button', { name: 'Buy' })).toBeNull();
    cleanup();
    api.getStatus.mockResolvedValue(view({ status: 'grace', license: license({ type: 'pro' }) }));
    renderPage();
    expect(await screen.findByText(/This subscription has ended.*buy Business again below/)).toBeTruthy();
    nothingToChange();
    expect(await screen.findByRole('button', { name: 'Buy' })).toBeTruthy();
  });

  it('still offers the page of an unpaid charge to an admin who comes back later', async () => {
    const unpaidSeats = { seats: 30, paymentUrl: 'https://invoice.stripe.test/i/1' };
    api.subscription.mockResolvedValue({ subscription: sub({ unpaidSeats }), revoked: false, keyUpdated: false });
    renderPage();
    expect((await screen.findByRole('link', { name: 'Finish payment' })).getAttribute('href')).toBe(unpaidSeats.paymentUrl);
    expect(screen.getByText(/payment for 30 users isn't finished/)).toBeTruthy();
  });

  it('keeps the page of an unpaid charge when an older billing service does not mention it', async () => {
    const older = (seats: number) => ({ subscription: sub({ seats, unpaidSeats: undefined }), revoked: false, keyUpdated: false });
    api.subscription.mockResolvedValue(older(25));
    api.changeSeats.mockResolvedValue({ paymentUrl: 'https://invoice.stripe.test/i/1' });
    renderPage();
    await screen.findByText(/Renews on/);
    type('Number of users', '30');
    click('Change seats');
    click('Change and pay');
    await screen.findByRole('link', { name: 'Finish payment' });
    window.dispatchEvent(new Event('focus'));
    await waitFor(() => expect(api.subscription).toHaveBeenCalledTimes(2));
    await act(async () => {});
    expect(screen.getByRole('link', { name: 'Finish payment' })).toBeTruthy();

    // Nor when a day's fresh key opens the panel anew.
    api.subscription.mockResolvedValueOnce({ ...older(25), keyUpdated: true });
    api.getStatus.mockResolvedValue(
      view({ status: 'active', license: license({ type: 'pro', seats: 25, licenseId: 'lic_fresh' }) }),
    );
    window.dispatchEvent(new Event('focus'));
    await waitFor(() => expect(api.subscription).toHaveBeenCalledTimes(4));
    await screen.findByText(/Renews on/);
    expect(screen.getByRole('link', { name: 'Finish payment' })).toBeTruthy();

    api.subscription.mockResolvedValue(older(30));
    window.dispatchEvent(new Event('focus'));
    await waitFor(() => expect(screen.queryByRole('link', { name: 'Finish payment' })).toBeNull());
  });

  it('drops the page of an unpaid charge once a later seat change goes through, with an older billing service too', async () => {
    const { unpaidSeats: _unsaid, ...older } = sub();
    api.subscription.mockResolvedValue({ subscription: older, revoked: false, keyUpdated: false });
    api.changeSeats.mockResolvedValueOnce({ paymentUrl: 'https://invoice.stripe.test/i/1' });
    renderPage();
    await screen.findByText(/Renews on/);
    type('Number of users', '30');
    click('Change seats');
    click('Change and pay');
    await screen.findByRole('link', { name: 'Finish payment' });
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());

    // Fewer seats from the renewal on: the key stays the same.
    const status = await api.getStatus();
    api.changeSeats.mockResolvedValueOnce({ ...installed('pro'), status, subscription: { ...older, renewalSeats: 10 } });
    type('Number of users', '10');
    click('Change seats');
    expect(await screen.findByText(/goes down to 10/)).toBeTruthy();
    expect(screen.queryByRole('link', { name: 'Finish payment' })).toBeNull();
  });

  it('calls a key in its last week ending only when no renewal follows it', async () => {
    const endDate = iso(3);
    const show = async (over: Partial<SubscriptionView> | null, status = 'expiring') => {
      cleanup();
      const subscription = sub({ licenseExpiresAt: endDate, ...over });
      if (over) api.subscription.mockResolvedValue({ subscription, revoked: false, keyUpdated: false });
      else api.subscription.mockRejectedValue(refusal('unreachable'));
      api.getStatus.mockResolvedValue(view({ status: status as 'expiring', license: license({ type: 'pro', endDate }) }));
      renderPage();
      await screen.findByText(over ? /Users: \d+, billed Yearly/ : /Couldn't read the subscription/);
    };
    await show({});
    expect(screen.getByText('Active')).toBeTruthy();
    expect(screen.queryByText('Grace period ends')).toBeNull();
    expect(screen.queryByText(/Need more time/)).toBeNull();
    // The last: another key is in force, and the subscription renews its own.
    for (const over of [{ cancelAtPeriodEnd: true }, { status: 'past_due' }, null, { licenseExpiresAt: iso(30) }]) {
      await show(over);
      expect(await screen.findByText('Ending soon')).toBeTruthy();
      expect(screen.getByText('Grace period ends')).toBeTruthy();
    }
    // In its grace the renewal has not come, whatever the subscription says.
    await show({}, 'grace');
    expect(screen.getByText('In grace period')).toBeTruthy();
  });

  it('reads the subscription again when Back brings the page out of the browser cache', async () => {
    api.subscription.mockResolvedValue({ subscription: sub(), revoked: false, keyUpdated: false });
    renderPage();
    await screen.findByText(/Renews on/);
    api.subscription.mockResolvedValue({ subscription: sub({ cancelAtPeriodEnd: true }), revoked: false, keyUpdated: false });
    window.dispatchEvent(Object.assign(new Event('pageshow'), { persisted: true }));
    expect(await screen.findByText(/Cancelled, ends on/)).toBeTruthy();
  });

  it('does not promise a renewal, nor change seats, while the last one is unpaid', async () => {
    api.subscription.mockResolvedValue({ subscription: sub({ status: 'past_due' }), revoked: false, keyUpdated: false });
    renderPage();
    expect(await screen.findByText(/last payment didn't go through.*Manage subscription to pay the open invoice/)).toBeTruthy();
    expect(screen.queryByText(/Renews on/)).toBeNull();
    expect(screen.queryByRole('button', { name: 'Change seats' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Manage subscription' })).toBeTruthy();
  });

  it('words a seat count below the people holding seats', async () => {
    api.subscription.mockResolvedValue({ subscription: sub(), revoked: false, keyUpdated: false });
    api.changeSeats.mockRejectedValue(refusal('seats_in_use'));
    renderPage();
    await screen.findByText(/Renews on/);
    type('Number of users', '3');
    click('Change seats');
    expect((await screen.findByRole('alert')).textContent).toMatch(/More people already hold a seat/);
  });

  it('opens the billing portal', async () => {
    const assign = vi.fn();
    api.subscription.mockResolvedValue({ subscription: sub(), revoked: false, keyUpdated: false });
    api.portal.mockResolvedValue({ url: 'https://billing.stripe.test/p/session/1' });
    renderPage();
    await screen.findByText(/Renews on/);
    Object.defineProperty(window, 'location', { value: { ...originalLocation, assign }, configurable: true });
    click('Manage subscription');
    await waitFor(() => expect(assign).toHaveBeenCalledWith('https://billing.stripe.test/p/session/1'));
    // Back from the portal brings the page out of the browser cache with the button still busy; it is freed.
    window.dispatchEvent(Object.assign(new Event('pageshow'), { persisted: true }));
    await waitFor(() =>
      expect((screen.getByRole('button', { name: 'Manage subscription' }) as HTMLButtonElement).disabled).toBe(false),
    );
  });

  it('says a revoked subscription keeps its key until the end and its grace', async () => {
    api.subscription.mockResolvedValue({ subscription: null, revoked: true, keyUpdated: false });
    renderPage();
    expect(await screen.findByText(/This subscription was revoked. The key here keeps working/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Manage subscription' })).toBeNull();
  });

  it('reloads the licence when reading the subscription installed a newer key', async () => {
    api.subscription.mockResolvedValue({ subscription: sub(), revoked: false, keyUpdated: true });
    renderPage();
    await waitFor(() => expect(api.getStatus).toHaveBeenCalledTimes(2));
    // The sidebar and General settings name the plan from their own cached read: it is refreshed too.
    await waitFor(() => expect(revalidate).toHaveBeenCalledWith(SWR_NS.licenseStatus));
    expect(revalidate).toHaveBeenCalledWith(SWR_NS.licenseNotice);
  });

  it('leaves the cached plan alone when the subscription read installed nothing', async () => {
    api.subscription.mockResolvedValue({ subscription: sub(), revoked: false, keyUpdated: false });
    renderPage();
    // The subscription's answer is on screen, so the read has finished.
    await screen.findByRole('button', { name: 'Manage subscription' });
    expect(revalidate).not.toHaveBeenCalledWith(SWR_NS.licenseStatus);
  });
});
