import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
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
  quote: vi.fn(),
  checkout: vi.fn(),
  claim: vi.fn(),
}));
vi.mock('../api', async (importOriginal) => ({ ...(await importOriginal<typeof import('../api')>()), LicenseApi: api }));

import LicensePage from '../page';
import type { InstallResult, LicenseStatusView, LicenseView } from '../types';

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
  upgradeGrace: null,
  ...over,
});

const installed = (type: string): InstallResult => ({
  installed: true,
  alreadyInstalled: false,
  status: view({ status: 'active', license: license({ type }), permissionSync: { allowed: true, until: iso(17) } }),
});

/** A refusal as apiClient rejects it, carrying the reason the backend relays. */
const refusal = (reasonCode: string | undefined, message = 'The site says no.', code = 'HTTP_PROCUREMENT_REFUSED') => {
  const response = {
    status: 409,
    statusText: 'Conflict',
    data: { error: { code, message, ...(reasonCode && { reasonCode }) } },
    headers: {},
    config: { headers: new AxiosHeaders() },
  };
  return { message, originalError: new AxiosError(message, '409', undefined, undefined, response) };
};

const renderPage = () =>
  render(
    <Theme>
      <LicensePage />
    </Theme>,
  );
const type = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });
const click = (name: string) => fireEvent.click(screen.getByRole('button', { name }));

beforeEach(() => {
  window.history.replaceState(null, '', '/workspace/license');
  api.getStatus.mockResolvedValue(view());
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
    ['unreachable', /couldn't be reached from this server/],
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
    ['expired', /This code has expired/],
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
    expect(await screen.findByText('Pro')).toBeTruthy();
    api.getStatus.mockResolvedValue(installed('pro').status);
    answerTrial(installed('trial'));
    await waitFor(() => expect(api.getStatus).toHaveBeenCalledTimes(2));
    expect(await screen.findByText('Pro')).toBeTruthy();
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

describe('License page: buying', () => {
  const originalLocation = window.location;
  afterEach(() => Object.defineProperty(window, 'location', { value: originalLocation, configurable: true }));

  it('asks for users, shows the price, then sends the browser to the checkout', async () => {
    const assign = vi.fn();
    api.getStatus.mockResolvedValue(view({ status: 'active', license: license() }));
    api.quote.mockResolvedValue({
      seats: 5,
      chargedSeats: 10,
      unlimited: false,
      listCents: 500000,
      discountCents: 150000,
      totalCents: 350000,
      currency: 'usd',
      launchOffer: true,
    });
    api.checkout.mockResolvedValue({ checkoutUrl: 'https://checkout.stripe.test/c/pay/cs_1' });
    renderPage();
    // The key is installed on the return, or by Check again while payment is still being confirmed.
    expect(await screen.findByText(/select Check again later/)).toBeTruthy();
    fireEvent.click(await screen.findByRole('button', { name: 'Buy' }));
    type('Number of users', '5');
    click('See price');
    await waitFor(() => expect(api.quote).toHaveBeenCalledWith(5));
    expect(await screen.findByText('Total for one year: $3,500.00')).toBeTruthy();
    expect(screen.getByText(/The minimum purchase is 10 users/)).toBeTruthy();
    expect(screen.getByText(/\$1,500.00 off the list price of \$5,000.00/)).toBeTruthy();
    Object.defineProperty(window, 'location', { value: { ...originalLocation, assign }, configurable: true });
    type('Email for the receipt and the key', 'buyer@example.com');
    click('Continue to payment');
    await waitFor(() => expect(assign).toHaveBeenCalledWith('https://checkout.stripe.test/c/pay/cs_1'));
    expect(api.checkout).toHaveBeenCalledWith('buyer@example.com', 5);
  });

  it('drops a price that arrives after the user count was changed, and buys the count that was priced', async () => {
    const price = (seats: number) => ({
      seats, chargedSeats: seats, unlimited: false, listCents: seats * 100000, discountCents: 0,
      totalCents: seats * 100000, currency: 'usd', launchOffer: false,
    });
    let answerFirst: (value: unknown) => void = () => undefined;
    api.quote.mockImplementationOnce(() => new Promise((resolve) => (answerFirst = resolve)));
    api.checkout.mockRejectedValue(refusal(undefined, 'stop here'));
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Buy' }));
    type('Number of users', '50');
    click('See price');
    type('Number of users', '20');
    answerFirst(price(50));
    await waitFor(() => expect(api.quote).toHaveBeenCalledTimes(1));
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(screen.queryByText(/Total for one year/)).toBeNull();
    api.quote.mockResolvedValueOnce(price(20));
    click('See price');
    expect(await screen.findByText('Total for one year: $20,000.00')).toBeTruthy();
    type('Email for the receipt and the key', 'buyer@example.com');
    click('Continue to payment');
    await waitFor(() => expect(api.checkout).toHaveBeenCalledWith('buyer@example.com', 20));
  });

  it('does not ask for a price for a number that is not a whole positive count', async () => {
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Buy' }));
    for (const value of ['0', '2.5', '-3']) {
      type('Number of users', value);
      expect((screen.getByRole('button', { name: 'See price' }) as HTMLButtonElement).disabled).toBe(true);
    }
  });

  it("shows the site's sentence when it refuses the purchase", async () => {
    api.quote.mockResolvedValue({
      seats: 10, chargedSeats: 10, unlimited: false, listCents: 1, discountCents: 0, totalCents: 1, currency: 'usd', launchOffer: false,
    });
    api.checkout.mockRejectedValue(refusal('already_purchased', 'This installation already bought a license this year.'));
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Buy' }));
    type('Number of users', '10');
    click('See price');
    await screen.findByLabelText('Email for the receipt and the key');
    type('Email for the receipt and the key', 'buyer@example.com');
    click('Continue to payment');
    expect((await screen.findByRole('alert')).textContent).toBe('This installation already bought a license this year.');
  });
});

describe('License page: the return from Stripe', () => {
  const arrive = (query: string) => window.history.replaceState(null, '', `/workspace/license${query}`);

  it('claims and installs the key, then clears the query', async () => {
    arrive('?checkout=done&session_id=cs_test_1');
    api.claim.mockResolvedValue({ claim: 'issued', ...installed('pro') });
    renderPage();
    await waitFor(() => expect(api.claim).toHaveBeenCalledWith('cs_test_1'));
    expect(await screen.findByText('Active')).toBeTruthy();
    expect(addToast).toHaveBeenCalledWith(expect.objectContaining({ title: expect.stringMatching(/Thank you/) }));
    expect(window.location.search).toBe('');
    expect(api.claim).toHaveBeenCalledTimes(1);
  });

  it('while payment is pending says the key will also arrive by email, and checks again on request', async () => {
    arrive('?checkout=done&session_id=cs_test_1');
    api.claim.mockResolvedValue({ claim: 'pending' });
    renderPage();
    expect(await screen.findByText(/Waiting for payment. The key will also arrive by email/)).toBeTruthy();
    api.claim.mockResolvedValue({ claim: 'issued', ...installed('pro') });
    click('Check again');
    expect(await screen.findByText('Active')).toBeTruthy();
    expect(api.claim).toHaveBeenCalledTimes(2);
  });

  it('a failed claim keeps the return address and offers Check again, which installs the key', async () => {
    arrive('?checkout=done&session_id=cs_test_1');
    api.claim.mockRejectedValueOnce(refusal('unreachable'));
    renderPage();
    expect((await screen.findByRole('alert')).textContent).toMatch(/couldn't be reached/);
    // A reload can still claim: the session id stays until the key is in.
    expect(window.location.search).toBe('?checkout=done&session_id=cs_test_1');
    api.claim.mockResolvedValueOnce({ claim: 'issued', ...installed('pro') });
    click('Check again');
    expect(await screen.findByText('Active')).toBeTruthy();
    expect(api.claim).toHaveBeenNthCalledWith(2, 'cs_test_1');
    expect(window.location.search).toBe('');
  });

  it('a pending claim keeps the return address too', async () => {
    arrive('?checkout=done&session_id=cs_test_1');
    api.claim.mockResolvedValue({ claim: 'pending' });
    renderPage();
    await screen.findByText(/Waiting for payment/);
    expect(window.location.search).toBe('?checkout=done&session_id=cs_test_1');
  });

  it('a cancelled payment says nothing was charged and claims nothing', async () => {
    arrive('?checkout=cancelled');
    renderPage();
    expect(await screen.findByText('Payment cancelled. Nothing was charged.')).toBeTruthy();
    expect(api.claim).not.toHaveBeenCalled();
  });

  it('a purchase not started here is worded plainly', async () => {
    arrive('?checkout=done&session_id=cs_test_1');
    api.claim.mockRejectedValue(refusal('no_checkout'));
    renderPage();
    expect((await screen.findByRole('alert')).textContent).toMatch(/No purchase was started from this installation/);
  });

  it('claims nothing on an ordinary visit', async () => {
    renderPage();
    await screen.findByText('Buy');
    expect(api.claim).not.toHaveBeenCalled();
  });
});
