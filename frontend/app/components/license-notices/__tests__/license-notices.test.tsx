import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('next/link', () => ({
  default: ({ href, children }: { href: string; children: React.ReactNode }) => <a href={href}>{children}</a>,
}));

const viewer = vi.hoisted(() => ({ isAdmin: null as boolean | null }));
vi.mock('@/lib/store/user-store', () => ({
  useUserStore: (selector: (s: typeof viewer) => unknown) => selector(viewer),
  selectIsAdmin: (s: typeof viewer) => s.isAdmin,
}));

const served = vi.hoisted(() => ({ notice: undefined as unknown }));
vi.mock('../use-license-notice', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../use-license-notice')>()),
  useLicenseNotice: () => served.notice,
}));

import enUS from '@/lib/i18n/locales/en-US.json';
import { LicenseBanners } from '../license-banners';
import { LimitedSourcesNote } from '../limited-sources-note';
import { ConnectorLicenseBadge } from '../connector-license-badge';
import { daysUntil, LICENSE_NOTICE_POLICY, reminderStep, type LicenseNotice } from '../use-license-notice';

const DAY = 24 * 60 * 60 * 1000;
const inDays = (days: number) => new Date(Date.now() + days * DAY - 60_000).toISOString();

const grace = (
  endsAt: string,
  key: 'missing' | 'startsLater' | 'ended' = 'missing',
  keyDate: string | null = null,
  keyIncludesSync = key === 'startsLater',
) => ({
  endsAt,
  key,
  keyDate,
  keyIncludesSync,
});
const shortDate = (iso: string) => new Date(iso).toLocaleDateString('en-US', { dateStyle: 'medium' });

const notice = (over: Partial<LicenseNotice> = {}): LicenseNotice => ({
  upgradeGrace: null,
  syncEnding: null,
  ended: null,
  permissionSync: true,
  notForProduction: false,
  connectors: { limited: 0, restoring: 0, items: [] },
  seatLimit: null,
  ...over,
});

const show = (ui: React.ReactElement) => render(<Theme>{ui}</Theme>);
const as = (role: 'admin' | 'member') => {
  viewer.isAdmin = role === 'admin';
};

beforeEach(() => {
  window.localStorage.clear();
  served.notice = undefined;
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe('reminders at 14, 7, 3 and 1 days', () => {
  it('names the reminder a countdown is in', () => {
    expect([30, 15, 14, 8, 7, 4, 3, 2, 1].map(reminderStep)).toEqual([
      'start', 'start', '14', '14', '7', '7', '3', '3', '1',
    ]);
    expect(daysUntil(new Date(Date.now() + 2.5 * DAY).toISOString())).toBe(3);
  });
});

describe('polling', () => {
  it('dedupes well inside the 5-minute poll, so every tick fetches', () => {
    expect(LICENSE_NOTICE_POLICY.refreshInterval).toBe(300_000);
    expect(LICENSE_NOTICE_POLICY.dedupingInterval).toBeLessThanOrEqual(LICENSE_NOTICE_POLICY.refreshInterval / 2);
  });
});

describe('LicenseBanners', () => {
  it('shows nothing when the server says nothing applies', () => {
    for (const role of ['admin', 'member'] as const) {
      as(role);
      served.notice = notice();
      const { container } = show(<LicenseBanners />);
      expect(container.textContent).toBe('');
      cleanup();
    }
  });

  it('during the grace: an admin gets a countdown and a link to the license page; a member nothing', () => {
    served.notice = notice({ upgradeGrace: grace(inDays(10)) });
    as('admin');
    show(<LicenseBanners />);
    expect(screen.getByText(/limited to the people who created them in 10 days/)).toBeTruthy();
    expect(screen.getByText('Install a license key').closest('a')?.getAttribute('href')).toBe('/workspace/license/');
    cleanup();
    as('member');
    const { container } = show(<LicenseBanners />);
    expect(container.textContent).toBe('');
  });

  it('a key dated ahead: says when it starts and that the grace keeps access on, with no install link', () => {
    as('admin');
    const start = inDays(12);
    served.notice = notice({ upgradeGrace: grace(inDays(9), 'startsLater', start) });
    const { container } = show(<LicenseBanners />);
    expect(container.textContent).toContain(`Your license key starts on ${shortDate(start)}`);
    expect(container.textContent).toContain(shortDate(inDays(9)));
    expect(container.textContent).toContain('If the grace ends first, only the people who created them can see their content');
    expect(screen.queryByText('Install a license key')).toBeNull();
    expect(container.querySelector('a')).toBeNull();
  });

  it('a key dated ahead without permission sync: says it lifts nothing when it starts, even after the grace', () => {
    as('admin');
    const start = inDays(12);
    served.notice = notice({ upgradeGrace: grace(inDays(9), 'startsLater', start, false) });
    const { container } = show(<LicenseBanners />);
    expect(container.textContent).toContain(`Your license key starts on ${shortDate(start)}, but it does not include copying access`);
    expect(container.textContent).toContain('even once the key starts');
    expect(container.textContent).not.toContain('If the grace ends first');
  });

  it('a key that ended inside the grace: says it ended, with no install-a-key link', () => {
    as('admin');
    const ended = inDays(-4);
    served.notice = notice({ upgradeGrace: grace(inDays(9), 'ended', ended) });
    const { container } = show(<LicenseBanners />);
    expect(container.textContent).toContain(`Your license key ended on ${shortDate(ended)}`);
    expect(screen.queryByText('Install a license key')).toBeNull();
    expect(screen.getByText('Open license settings').closest('a')?.getAttribute('href')).toBe('/workspace/license/');
  });

  it('a key running out: says when it ends and when permission sync stops; a member nothing', () => {
    as('admin');
    const ended = inDays(-2);
    const stops = inDays(12);
    served.notice = notice({ syncEnding: { endsAt: stops, keyType: 'trial', keyDate: ended, keyEnded: true } });
    const { container } = show(<LicenseBanners />);
    expect(container.textContent).toContain(`Your license key ended on ${shortDate(ended)}`);
    expect(container.textContent).toContain(`until ${shortDate(stops)}`);
    expect(container.textContent).not.toContain('upgrade grace');
    expect(screen.getByText('Open license settings').closest('a')?.getAttribute('href')).toBe('/workspace/license/');
    cleanup();
    served.notice = notice({
      syncEnding: { endsAt: inDays(6), keyType: 'development', keyDate: inDays(3), keyEnded: false },
    });
    expect(show(<LicenseBanners />).container.textContent).toContain(`Your license key ends on ${shortDate(inDays(3))}`);
    cleanup();
    as('member');
    expect(show(<LicenseBanners />).container.textContent).toBe('');
  });

  it('a dismissed countdown comes back at the next reminder', () => {
    as('admin');
    served.notice = notice({ upgradeGrace: grace(inDays(10)) });
    show(<LicenseBanners />);
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }));
    expect(screen.queryByText(/in 10 days/)).toBeNull();
    cleanup();
    show(<LicenseBanners />);
    expect(screen.queryByText(/in 10 days/)).toBeNull();
    cleanup();
    served.notice = notice({ upgradeGrace: grace(inDays(7)) });
    show(<LicenseBanners />);
    expect(screen.getByText(/in 7 days/)).toBeTruthy();
  });

  it('limited: an admin is told how many and that nothing was deleted', () => {
    as('admin');
    served.notice = notice({
      permissionSync: false,
      connectors: {
        limited: 2,
        restoring: 0,
        items: [
          { id: 'a', name: 'Drive', type: 'DRIVE', state: 'limited', status: 'IDLE' },
          { id: 'b', name: 'Jira', type: 'JIRA', state: 'limited', status: 'IDLE' },
        ],
      },
    });
    show(<LicenseBanners />);
    expect(screen.getByText(/2 company-wide connectors are limited/)).toBeTruthy();
    expect(screen.getByText(/can open only what they could already open\. If such a connector was added without a key and never synced with one, nobody can open its content/)).toBeTruthy();
    expect(screen.getByText(/Nothing was deleted/)).toBeTruthy();
  });

  it('ended: an admin is told once per key, and not beside the banner for limited connectors', () => {
    const keyDate = inDays(-20);
    const words = `Your license key ended on ${shortDate(keyDate)}, so paid features are off.`;
    const text = () => show(<LicenseBanners />).container.textContent ?? '';
    as('member');
    served.notice = notice({ permissionSync: false, ended: { keyDate } });
    expect(text()).toBe('');
    cleanup();
    as('admin');
    expect(text()).toContain(words);
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss' }));
    cleanup();
    expect(text()).toBe('');
    cleanup();
    served.notice = notice({ permissionSync: false, ended: { keyDate: inDays(-15) } });
    expect(text()).toContain('Your license key ended on');
    cleanup();
    served.notice = notice({
      permissionSync: false,
      ended: { keyDate: inDays(-15) },
      connectors: { limited: 1, restoring: 0, items: [] },
    });
    expect(text()).toContain('1 company-wide connector is limited');
    expect(screen.queryByText(/Your license key ended on/)).toBeNull();
  });

  it('restoring: an admin sees each connector and its sync; a member a line with no names', () => {
    const restoring = notice({
      connectors: {
        limited: 0,
        restoring: 2,
        items: [
          { id: 'a', name: 'Drive', type: 'DRIVE', state: 'restoring', status: 'FULL_SYNCING' },
          { id: 'b', name: 'Jira', type: 'JIRA', state: 'restoring', status: 'QUEUED' },
        ],
      },
    });
    as('admin');
    served.notice = restoring;
    show(<LicenseBanners />);
    expect(screen.getByText(/2 connectors are running the full syncs/)).toBeTruthy();
    expect(screen.getByText('Drive: syncing · Jira: waiting to sync')).toBeTruthy();
    cleanup();
    as('member');
    served.notice = notice({ connectors: { limited: 0, restoring: 2, items: null } });
    const { container } = show(<LicenseBanners />);
    expect(container.textContent).toMatch(/Access to some company sources is being restored/);
    expect(container.textContent).not.toMatch(/Drive|Jira/);
  });

  it('a development key: "not for production" for everyone', () => {
    for (const role of ['admin', 'member'] as const) {
      as(role);
      served.notice = notice({ notForProduction: true });
      show(<LicenseBanners />);
      expect(screen.getByText(/It is not for production use/)).toBeTruthy();
      cleanup();
    }
  });

  describe('users over the seats', () => {
    const seats = (refusing: boolean, refuseFrom: string | null = inDays(refusing ? -1 : 9)) => ({
      seats: 10,
      used: 12,
      over: 2,
      refuseFrom,
      refusing,
    });

    it('during the warning: an admin gets the count, the seats and the day the paid features stop', () => {
      as('admin');
      const until = inDays(9);
      served.notice = notice({ seatLimit: seats(false, until) });
      const { container } = show(<LicenseBanners />);
      expect(container.textContent).toContain(
        `Your install has 12 users, counting invited and deactivated ones; your license covers 10. No new users can be added, and paid features stop on ${shortDate(until)}.`,
      );
      expect(screen.getByText('Open license settings').closest('a')?.getAttribute('href')).toBe('/workspace/license/');
    });

    it('once the paid features stopped: an admin is told so', () => {
      as('admin');
      served.notice = notice({ seatLimit: seats(true) });
      const { container } = show(<LicenseBanners />);
      expect(container.textContent).toContain(
        "Your install is over its licensed users. New users can't be added and paid features are off until you remove users (deactivating them does not free a seat) or license more users.",
      );
      expect(container.textContent).not.toContain('active users');
    });

    it('a member sees nothing, even if the answer carried the seats', () => {
      as('member');
      served.notice = notice({ seatLimit: seats(true) });
      const { container } = show(<LicenseBanners />);
      expect(container.textContent).toBe('');
    });

    it('within the seats: nothing', () => {
      as('admin');
      served.notice = notice({ seatLimit: { seats: 10, used: 9, over: 0, refuseFrom: null, refusing: false } });
      const { container } = show(<LicenseBanners />);
      expect(container.textContent).toBe('');
    });

    it('all seats in use: an admin is told before anyone is refused; dismissed, it is back when the seats change', () => {
      as('admin');
      const full = (seats: number) =>
        notice({ seatLimit: { seats, used: seats, over: 0, refuseFrom: null, refusing: false } });
      served.notice = full(10);
      const { container } = show(<LicenseBanners />);
      expect(container.textContent).toContain('All seats on your license (10) are in use');
      fireEvent.click(screen.getByLabelText('Dismiss'));
      expect(container.textContent).toBe('');
      cleanup();
      expect(show(<LicenseBanners />).container.textContent).toBe('');
      cleanup();
      served.notice = full(12);
      expect(show(<LicenseBanners />).container.textContent).toContain('All seats on your license (12)');
    });
  });
});

describe('LimitedSourcesNote', () => {
  it('tells a member their results may be shorter, without names, and says nothing to an admin', () => {
    served.notice = notice({ permissionSync: false, connectors: { limited: 1, restoring: 0, items: null } });
    as('member');
    show(<LimitedSourcesNote />);
    expect(screen.getByRole('status').textContent).toMatch(/aren't included in your results/);
    cleanup();
    as('admin');
    const { container } = show(<LimitedSourcesNote />);
    expect(container.textContent).toBe('');
  });

  it('says nothing to a member when no connector they lack is limited', () => {
    as('member');
    served.notice = notice();
    const { container } = show(<LimitedSourcesNote />);
    expect(container.textContent).toBe('');
  });
});

describe('ConnectorLicenseBadge', () => {
  const items = [
    { id: 'a', name: 'Drive', type: 'DRIVE', state: 'affected' as const, status: 'IDLE' },
    { id: 'b', name: 'Jira', type: 'JIRA', state: 'limited' as const, status: 'IDLE' },
    { id: 'c', name: 'Wiki', type: 'CONFLUENCE', state: 'restoring' as const, status: 'SYNCING' },
  ];

  it('marks each listed connector for an admin', () => {
    as('admin');
    served.notice = notice({ upgradeGrace: grace(inDays(5)), connectors: { limited: 1, restoring: 1, items } });
    for (const [id, label] of [['a', 'Will be limited'], ['b', 'Limited'], ['c', 'Restoring access']]) {
      show(<ConnectorLicenseBadge connectorId={id} />);
      expect(screen.getByText(label)).toBeTruthy();
      cleanup();
    }
  });

  it.each([
    ['missing' as const, null, false, 'which needs a license key'],
    ['startsLater' as const, inDays(12), true, 'after the upgrade grace ends'],
    ['startsLater' as const, inDays(3), false, 'does not include copying access'],
    // Dated after the grace, but without permission sync: its start lifts nothing.
    ['startsLater' as const, inDays(12), false, 'does not include copying access'],
  ])('explains a connector that will be limited when the key is %s (%s, includes sync: %s)', async (key, keyDate, keyIncludesSync, words) => {
    // The opened tooltip measures itself; jsdom has no ResizeObserver.
    vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
    as('admin');
    served.notice = notice({
      upgradeGrace: grace(inDays(5), key, keyDate, keyIncludesSync),
      connectors: { limited: 0, restoring: 0, items },
    });
    show(<ConnectorLicenseBadge connectorId="a" />);
    fireEvent.focus(screen.getByText('Will be limited'));
    expect((await screen.findAllByText(new RegExp(words))).length).toBeGreaterThan(0);
    if (key === 'startsLater') expect(screen.queryAllByText(/which needs a license key/)).toHaveLength(0);
    if (words.startsWith('does not')) expect(screen.queryAllByText(/after the upgrade grace ends/)).toHaveLength(0);
  });

  it('explains a connector that will be limited when the key in force runs out, with that date', async () => {
    vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
    as('admin');
    const stops = inDays(12);
    served.notice = notice({
      syncEnding: { endsAt: stops, keyType: 'trial', keyDate: inDays(-2), keyEnded: true },
      connectors: { limited: 0, restoring: 0, items },
    });
    show(<ConnectorLicenseBadge connectorId="a" />);
    fireEvent.focus(screen.getByText('Will be limited'));
    expect((await screen.findAllByText(new RegExp(`from ${shortDate(stops)}`))).length).toBeGreaterThan(0);
  });

  it('says who can open a limited connector: its creator what they already could, nobody one added without a key', async () => {
    as('admin');
    served.notice = notice({ connectors: { limited: 1, restoring: 0, items } });
    show(<ConnectorLicenseBadge connectorId="b" />);
    fireEvent.focus(screen.getByText('Limited'));
    const said = (await screen.findAllByText(/could already open/))[0].textContent ?? '';
    expect(said).toContain('The person who created it can open only what they could already open.');
    expect(said).toContain('If it was added without a key and never synced with one, nobody can open its content.');
    expect(said).not.toContain('can see its content');
  });

  it('says that nobody can open one added without a key of the limited connectors alone, not of every connector', () => {
    const { license } = enUS.workspace;
    for (const said of [license.permissionSyncOff, license.keyLacksPermissionSync, enUS.licenseNotices.limited_other]) {
      expect(said).toContain('If such a connector was added without a key and never synced with one, nobody can open its content.');
    }
    expect(enUS.licenseNotices.limited_one).toContain('If it was added without a key and never synced with one, nobody can open its content.');
  });

  it('shows nothing on an unlisted connector (storage and database ones never are), nor to a member', () => {
    as('admin');
    served.notice = notice({ connectors: { limited: 1, restoring: 1, items } });
    const unlisted = show(<ConnectorLicenseBadge connectorId="s3" />);
    expect(unlisted.container.textContent).toBe('');
    cleanup();
    as('member');
    const member = show(<ConnectorLicenseBadge connectorId="b" />);
    expect(member.container.textContent).toBe('');
  });

  it('stands in for the fallback badge on a listed connector, and shows the fallback otherwise', () => {
    as('admin');
    served.notice = notice({ connectors: { limited: 1, restoring: 1, items } });
    // One limit badge per card: the card passes its own limit badge as the fallback.
    show(<ConnectorLicenseBadge connectorId="b" fallback={<span>card limit badge</span>} />);
    expect(screen.getAllByText('Limited')).toHaveLength(1);
    expect(screen.queryByText('card limit badge')).toBeNull();
    cleanup();
    show(<ConnectorLicenseBadge connectorId="s3" fallback={<span>card limit badge</span>} />);
    expect(screen.getByText('card limit badge')).toBeTruthy();
  });
});
