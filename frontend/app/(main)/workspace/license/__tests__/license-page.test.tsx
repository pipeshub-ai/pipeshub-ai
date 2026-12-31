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
vi.mock('@/app/components/ui/lottie-loader', () => ({ LottieLoader: () => <div>loading</div> }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));

const api = vi.hoisted(() => ({ getStatus: vi.fn(), install: vi.fn(), subscription: vi.fn() }));
vi.mock('../api', async (importOriginal) => ({ ...(await importOriginal<typeof import('../api')>()), LicenseApi: api }));

import LicensePage from '../page';
import type { LicenseStatusView, LicenseView } from '../types';

const DAY = 24 * 60 * 60 * 1000;
const iso = (offsetDays: number) => new Date(Date.now() + offsetDays * DAY).toISOString();

const license = (over: Partial<LicenseView> = {}): LicenseView => ({
  licenseId: 'lic-1',
  licensee: 'Example Labs',
  type: 'pro',
  seats: 25,
  features: ['permissionSync'],
  url: 'https://search.example.test',
  notForProduction: false,
  startDate: iso(-10),
  endDate: iso(300),
  graceEndsAt: iso(303),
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

/** A refusal as apiClient rejects it: a ProcessedError whose originalError is the axios error. */
const refusal = (code: string, message = 'server words') => {
  const response = {
    status: 400,
    statusText: 'Bad Request',
    data: { error: { code, message } },
    headers: {},
    config: { headers: new AxiosHeaders() },
  };
  return { message, originalError: new AxiosError(message, '400', undefined, undefined, response) };
};

const renderPage = () =>
  render(
    <Theme>
      <LicensePage />
    </Theme>,
  );

const paste = (text: string) => fireEvent.change(screen.getByLabelText('License key'), { target: { value: text } });

beforeEach(() => {
  api.getStatus.mockResolvedValue(view());
  // A purchased key shows its subscription; these tests are about the key itself.
  api.subscription.mockResolvedValue({ subscription: null, revoked: false, keyUpdated: false });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('License page: status', () => {
  it('shows a pro key in force with its seats and permission sync on', async () => {
    api.getStatus.mockResolvedValue(
      view({ status: 'active', license: license(), permissionSync: { allowed: true, until: iso(303) } }),
    );
    renderPage();
    expect(await screen.findByText('Active')).toBeTruthy();
    expect(screen.getByText('Business')).toBeTruthy();
    expect(screen.getByText('25')).toBeTruthy();
    expect(screen.getByText('On')).toBeTruthy();
    expect(screen.queryByText('Not for production')).toBeNull();
    expect(screen.queryByText('Start 14-day trial')).toBeNull();
  });

  it('does not call a key active once too many users turned its features off', async () => {
    const key = license({ type: 'pro', seats: 10 });
    api.getStatus.mockResolvedValue(view({ status: 'active', license: key, seatLimit: { used: 12, refusing: false } }));
    renderPage();
    expect(await screen.findByText('Active')).toBeTruthy();
    cleanup();
    api.getStatus.mockResolvedValue(view({ status: 'active', license: key, seatLimit: { used: 12, refusing: true } }));
    renderPage();
    expect(await screen.findByText('Paid features off: too many users')).toBeTruthy();
    expect(screen.queryByText('Active')).toBeNull();
  });

  it('marks a development key as not for production, with unlimited shown in words', async () => {
    api.getStatus.mockResolvedValue(
      view({
        status: 'active',
        license: license({ type: 'development', notForProduction: true, seats: 'unlimited' }),
        permissionSync: { allowed: true, until: iso(303) },
      }),
    );
    renderPage();
    expect(await screen.findByText('Not for production')).toBeTruthy();
    expect(screen.getByText('Business development key')).toBeTruthy();
    expect(screen.getByText('Unlimited')).toBeTruthy();
  });

  it('with no key: permission sync off, no grace, the trial started here, no outside link', async () => {
    api.getStatus.mockResolvedValue(view({ permissionSync: { allowed: false, until: null } }));
    renderPage();
    expect(await screen.findByText('No license key')).toBeTruthy();
    expect(screen.getByText('Off')).toBeTruthy();
    expect(screen.queryByText(/Permission sync stays on until/)).toBeNull();
    expect(screen.getByRole('button', { name: 'Start 14-day trial' })).toBeTruthy();
    expect(document.querySelector('a')).toBeNull();
  });

  it('during the upgrade grace: the end date', async () => {
    const endsAt = iso(10);
    api.getStatus.mockResolvedValue(
      view({ permissionSync: { allowed: true, until: endsAt }, upgradeGrace: { endsAt, affected: true } }),
    );
    renderPage();
    expect(await screen.findByText(/Permission sync stays on until/)).toBeTruthy();
    expect(document.querySelector('a')).toBeNull();
  });

  it('a key that ended inside the grace leaves the grace up', async () => {
    const endsAt = iso(6);
    api.getStatus.mockResolvedValue(
      view({
        status: 'expired',
        license: license({ type: 'trial', startDate: iso(-20), endDate: iso(-6), graceEndsAt: iso(-3) }),
        permissionSync: { allowed: true, until: endsAt },
        upgradeGrace: { endsAt, affected: true },
      }),
    );
    renderPage();
    expect(await screen.findByText(/Permission sync stays on until/)).toBeTruthy();
  });

  it.each([
    ['in its own grace', 'grace', iso(2), true],
    ['without permission sync', 'active', iso(303), false],
  ])('a key %s that ends before the upgrade grace leaves the grace up', async (_, status, keyGrace, sync) => {
    const endsAt = iso(10);
    api.getStatus.mockResolvedValue(
      view({
        status: status as LicenseStatusView['status'],
        license: license({ graceEndsAt: keyGrace, features: sync ? ['permissionSync'] : [] }),
        permissionSync: { allowed: true, until: endsAt },
        upgradeGrace: { endsAt, affected: true },
      }),
    );
    renderPage();
    expect(await screen.findByText(/Permission sync stays on until/)).toBeTruthy();
  });

  it('a key with permission sync that outlasts the upgrade grace hides the grace', async () => {
    api.getStatus.mockResolvedValue(
      view({
        status: 'active',
        license: license(),
        permissionSync: { allowed: true, until: iso(303) },
        upgradeGrace: { endsAt: iso(10), affected: true },
      }),
    );
    renderPage();
    expect(await screen.findByText('Active')).toBeTruthy();
    expect(screen.queryByText(/Permission sync stays on until/)).toBeNull();
  });

  it('after the grace with no key: permission sync off and what that means', async () => {
    api.getStatus.mockResolvedValue(
      view({ permissionSync: { allowed: false, until: null }, upgradeGrace: { endsAt: iso(-1), affected: true } }),
    );
    renderPage();
    expect(await screen.findByText('Off')).toBeTruthy();
    expect(screen.getByText(/Nothing was deleted/)).toBeTruthy();
  });
});

describe('License page: asking sales for more time', () => {
  for (const [status, label, ends] of [
    ['expiring', 'Ending soon', 20],
    ['grace', 'In grace period', -3],
    ['expired', 'Expired', -30],
  ] as const) {
    it(`offers an email to sales when the key is ${status}`, async () => {
      api.getStatus.mockResolvedValue(
        view({
          status,
          license: license({ type: 'trial', endDate: iso(ends), graceEndsAt: iso(ends + 14) }),
          permissionSync: { allowed: status !== 'expired', until: null },
        }),
      );
      renderPage();
      expect(await screen.findByText(label)).toBeTruthy();
      const link = screen.getByRole('link', { name: 'sales@pipeshub.com' });
      expect(link.getAttribute('href')).toBe('mailto:sales@pipeshub.com');
      expect(link.parentElement?.textContent).toBe('Need more time? Email sales@pipeshub.com.');
    });
  }

  it('does not offer it while the key has time left', async () => {
    api.getStatus.mockResolvedValue(
      view({ status: 'active', license: license(), permissionSync: { allowed: true, until: iso(303) } }),
    );
    renderPage();
    expect(await screen.findByText('Active')).toBeTruthy();
    expect(screen.queryByRole('link', { name: 'sales@pipeshub.com' })).toBeNull();
  });
});

describe('License page: a key dated ahead, and a key without permission sync', () => {
  it('pending: shows the upcoming key with its start date, and no trial or install-a-key callout', async () => {
    const upcoming = license({ licensee: 'Future Labs', seats: 40, startDate: iso(5), endDate: iso(370) });
    api.getStatus.mockResolvedValue(
      view({ status: 'pending', upcoming, permissionSync: { allowed: false, until: null } }),
    );
    renderPage();
    expect(await screen.findByText('Starts later')).toBeTruthy();
    expect(screen.getByText('Future Labs')).toBeTruthy();
    expect(screen.getByText('Business')).toBeTruthy();
    expect(screen.getByText('40')).toBeTruthy();
    const starts = new Date(upcoming.startDate).toLocaleDateString('en-US', { dateStyle: 'medium' });
    expect(screen.getByText(`This key starts on ${starts}.`)).toBeTruthy();
    expect(screen.queryByText('Start 14-day trial')).toBeNull();
    expect(screen.queryByText(/Nothing was deleted/)).toBeNull();
  });

  it('expired with a key coming up: no trial', async () => {
    api.getStatus.mockResolvedValue(
      view({
        status: 'expired',
        license: license({ startDate: iso(-400), endDate: iso(-30), graceEndsAt: iso(-27) }),
        upcoming: license({ licenseId: 'lic-2', startDate: iso(3), endDate: iso(368) }),
        permissionSync: { allowed: false, until: null },
      }),
    );
    renderPage();
    expect(await screen.findByText('Expired')).toBeTruthy();
    expect(screen.getByText('Next key starts')).toBeTruthy();
    expect(screen.queryByText('Start 14-day trial')).toBeNull();
    expect(screen.queryByText(/install a key, and each connector/)).toBeNull();
  });

  it('an active key without permission sync says so, not "install a key"', async () => {
    api.getStatus.mockResolvedValue(
      view({ status: 'active', license: license({ features: [] }), permissionSync: { allowed: false, until: null } }),
    );
    renderPage();
    expect(await screen.findByText(/This key does not include permission sync/)).toBeTruthy();
    expect(screen.queryByText(/Nothing was deleted: install a key, and/)).toBeNull();
    expect(screen.queryByText('Start 14-day trial')).toBeNull();
  });

  it('no key and permission sync off: the install-a-key callout and the trial', async () => {
    api.getStatus.mockResolvedValue(view({ permissionSync: { allowed: false, until: null } }));
    renderPage();
    expect(await screen.findByText(/Nothing was deleted: install a key that includes permission sync, and/)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Start 14-day trial' })).toBeTruthy();
  });
});

describe('License page: installing a key', () => {
  it('sends the pasted file as JSON and shows the new status', async () => {
    const file = { license: { licenseId: 'lic-1' }, signature: 'sig' };
    api.install.mockResolvedValue({
      installed: true,
      alreadyInstalled: false,
      status: view({ status: 'active', license: license(), permissionSync: { allowed: true, until: iso(303) } }),
    });
    renderPage();
    await screen.findByText('No license key');
    paste(JSON.stringify(file));
    fireEvent.click(screen.getByRole('button', { name: 'Install key' }));
    await waitFor(() => expect(api.install).toHaveBeenCalledWith(file));
    expect(await screen.findByText('Active')).toBeTruthy();
    expect(addToast).toHaveBeenCalledWith(expect.objectContaining({ title: 'License key installed' }));
  });

  it('clears a failed first load once a key is installed', async () => {
    api.getStatus.mockRejectedValueOnce(new Error('down'));
    api.install.mockResolvedValue({
      installed: true,
      alreadyInstalled: false,
      status: view({ status: 'active', license: license(), permissionSync: { allowed: true, until: iso(303) } }),
    });
    renderPage();
    expect(await screen.findByText(/Couldn't load the license status/)).toBeTruthy();
    paste('{"license":{}}');
    fireEvent.click(screen.getByRole('button', { name: 'Install key' }));
    expect(await screen.findByText('Active')).toBeTruthy();
    expect(screen.queryByText(/Couldn't load the license status/)).toBeNull();
  });

  it('keeps the key box and the upload button locked while a key installs', async () => {
    let finish: (value: unknown) => void = () => {};
    api.install.mockReturnValue(new Promise((resolve) => (finish = resolve)));
    renderPage();
    await screen.findByText('No license key');
    paste('{"license":{}}');
    fireEvent.click(screen.getByRole('button', { name: 'Install key' }));
    await waitFor(() => expect((screen.getByLabelText('License key') as HTMLTextAreaElement).disabled).toBe(true));
    expect((screen.getByRole('button', { name: 'Upload file' }) as HTMLButtonElement).disabled).toBe(true);
    finish({ installed: true, alreadyInstalled: false, status: view() });
    await waitFor(() => expect((screen.getByLabelText('License key') as HTMLTextAreaElement).disabled).toBe(false));
  });

  it('refuses text that is not JSON without calling the server', async () => {
    renderPage();
    await screen.findByText('No license key');
    paste('not a key');
    fireEvent.click(screen.getByRole('button', { name: 'Install key' }));
    expect((await screen.findByRole('alert')).textContent).toMatch(/isn't a license key file/);
    expect(api.install).not.toHaveBeenCalled();
  });

  it.each([
    ['HTTP_LICENSE_BAD_SIGNATURE', /signature doesn't match/],
    ['HTTP_LICENSE_ADDRESS_REQUIRED', /doesn't name the web address/],
    ['HTTP_LICENSE_WRONG_ADDRESS', /different web address/],
    ['HTTP_LICENSE_EXPIRED', /already ended/],
  ])('words the %s refusal plainly', async (code, words) => {
    api.install.mockRejectedValue(refusal(code));
    renderPage();
    await screen.findByText('No license key');
    paste('{"license":{}}');
    fireEvent.click(screen.getByRole('button', { name: 'Install key' }));
    expect((await screen.findByRole('alert')).textContent).toMatch(words);
  });

  it("another installation's key: says whom to ask, and shows the installation ID they need", async () => {
    const installId = 'acac0002-0000-4000-8000-000000000002';
    api.install.mockRejectedValue(refusal('HTTP_LICENSE_WRONG_INSTALL'));
    renderPage();
    await screen.findByText('No license key');
    expect(screen.queryByText('Installation ID')).toBeNull();
    // The refusal gave this installation its ID.
    api.getStatus.mockResolvedValue(view({ installId }));
    paste('{"license":{}}');
    fireEvent.click(screen.getByRole('button', { name: 'Install key' }));
    expect((await screen.findByRole('alert')).textContent).toContain('sales@pipeshub.com');
    expect(await screen.findByText(installId)).toBeTruthy();
    expect(screen.getByText('Installation ID')).toBeTruthy();
  });

  it("keeps the server's sentence for a rarer refusal", async () => {
    api.install.mockRejectedValue(refusal('HTTP_LICENSE_NEVER_IN_FORCE', 'This license would never take effect.'));
    renderPage();
    await screen.findByText('No license key');
    paste('{"license":{}}');
    fireEvent.click(screen.getByRole('button', { name: 'Install key' }));
    expect((await screen.findByRole('alert')).textContent).toBe('This license would never take effect.');
  });

  it('reads an uploaded key file into the box', async () => {
    renderPage();
    await screen.findByText('No license key');
    const upload = new File(['{"license":{"licenseId":"x"}}'], 'key.json', { type: 'application/json' });
    // jsdom's File has no text(); browsers do.
    Object.defineProperty(upload, 'text', { value: async () => '{"license":{"licenseId":"x"}}' });
    fireEvent.change(screen.getByTestId('license-file-input'), { target: { files: [upload] } });
    await waitFor(() =>
      expect((screen.getByLabelText('License key') as HTMLTextAreaElement).value).toBe('{"license":{"licenseId":"x"}}'),
    );
  });

  it('forgets the picked file, so the same file can be picked again', async () => {
    renderPage();
    await screen.findByText('No license key');
    const input = screen.getByTestId('license-file-input') as HTMLInputElement;
    // A browser fires no change event for a file the input already holds; jsdom cannot show that, so watch the clear.
    const cleared = vi.fn();
    Object.defineProperty(input, 'value', { configurable: true, get: () => '', set: cleared });
    const upload = new File(['x'], 'key.json', { type: 'application/json' });
    Object.defineProperty(upload, 'text', { value: async () => '{"license":{}}' });
    fireEvent.change(input, { target: { files: [upload] } });
    expect(cleared).toHaveBeenCalledWith('');
    await waitFor(() =>
      expect((screen.getByLabelText('License key') as HTMLTextAreaElement).value).toBe('{"license":{}}'),
    );
  });

  it('keeps a key typed while an earlier file was still being read', async () => {
    renderPage();
    await screen.findByText('No license key');
    let release: (text: string) => void = () => {};
    const upload = new File(['old'], 'key.json', { type: 'application/json' });
    Object.defineProperty(upload, 'text', { value: () => new Promise<string>((resolve) => (release = resolve)) });
    fireEvent.change(screen.getByTestId('license-file-input'), { target: { files: [upload] } });
    paste('{"typed":true}');
    release('{"from":"file"}');
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect((screen.getByLabelText('License key') as HTMLTextAreaElement).value).toBe('{"typed":true}');
  });

  it('says when a picked file cannot be read and keeps what the box holds', async () => {
    renderPage();
    await screen.findByText('No license key');
    paste('{"kept":true}');
    const upload = new File(['x'], 'key.json', { type: 'application/json' });
    Object.defineProperty(upload, 'text', { value: () => Promise.reject(new Error('unreadable')) });
    fireEvent.change(screen.getByTestId('license-file-input'), { target: { files: [upload] } });
    expect((await screen.findByRole('alert')).textContent).toMatch(/Couldn't read that file/);
    expect((screen.getByLabelText('License key') as HTMLTextAreaElement).value).toBe('{"kept":true}');
  });
});
