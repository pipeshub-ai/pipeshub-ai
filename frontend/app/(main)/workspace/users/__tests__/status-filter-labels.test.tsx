/** The users page's Status filter names each status in the language the user picked. */
import React from 'react';
import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, cleanup, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
// The page pulls in the app's own i18n setup, so its instance is the one React reads here.
import { i18n } from '@/lib/i18n';

vi.mock('next/navigation', () => ({
  useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
}));

vi.mock('@/config', () => ({
  useAuthStore: (selector: (s: { user: null }) => unknown) => selector({ user: null }),
  UsersPageHeaderActions: () => null,
  useMemberAccountActions: () => ({ action: () => false, dialog: null }),
  useUserRowExtras: () => ({ memberActions: () => [], element: null }),
}));

vi.mock('@/lib/store/user-store', () => ({
  useUserStore: (selector: (s: { isAdmin: boolean; isProfileInitialized: boolean; profile: null }) => unknown) =>
    selector({ isAdmin: true, isProfileInitialized: true, profile: null }),
  selectIsAdmin: (s: { isAdmin: boolean }) => s.isAdmin,
  selectIsProfileInitialized: (s: { isProfileInitialized: boolean }) => s.isProfileInitialized,
}));

vi.mock('../api', () => ({ UsersApi: { fetchMergedUsers: vi.fn(async () => ({ users: [], totalCount: 0 })) } }));
vi.mock('../../mail/api', () => ({ SmtpApi: { isConfigured: vi.fn(async () => true) } }));
vi.mock('../../profile/api', () => ({ ProfileApi: {} }));
vi.mock('../components', () => ({ InviteUsersSidebar: () => null, UserProfileSidebar: () => null }));

// The real filter bar opens each filter in a popover; rendering them all keeps the test on the labels.
vi.mock('../../components', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../components')>();
  return {
    ...actual,
    EntityFilterBar: ({ filters, renderFilter }: { filters: { key: string }[]; renderFilter: (f: unknown) => React.ReactNode }) => (
      <div>{filters.map((f) => <div key={f.key}>{renderFilter(f)}</div>)}</div>
    ),
  };
});
vi.mock('@/app/components/ui', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/app/components/ui')>();
  return {
    ...actual,
    FilterDropdown: ({ options }: { options: { value: string; label: string }[] }) => (
      <ul>{options.map((o) => <li key={o.value}>{o.label}</li>)}</ul>
    ),
  };
});

import UsersPage from '../page';

describe('Users page — Status filter', () => {
  afterEach(async () => {
    cleanup();
    await i18n.changeLanguage('en-US');
  });

  it('names the statuses in Italian', async () => {
    await i18n.changeLanguage('it-IT');
    render(
      <Theme>
        <UsersPage />
      </Theme>
    );

    expect(await screen.findByText('Attivo')).toBeDefined();
    expect(screen.getByText('In attesa')).toBeDefined();
    expect(screen.getByText('Bloccato')).toBeDefined();
  });
});
