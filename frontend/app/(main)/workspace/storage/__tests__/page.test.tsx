import React from 'react';
import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, screen, cleanup } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';

const replace = vi.hoisted(() => vi.fn());
vi.mock('next/navigation', () => ({ useRouter: () => ({ replace }) }));

const user = vi.hoisted(() => ({ isAdmin: true as boolean | null, isProfileInitialized: true }));
vi.mock('@/lib/store/user-store', () => ({
  useUserStore: (selector: (s: typeof user) => unknown) => selector(user),
  selectIsAdmin: (s: typeof user) => s.isAdmin,
  selectIsProfileInitialized: (s: typeof user) => s.isProfileInitialized,
}));

vi.mock('@/app/(main)/onboarding/components/step-storage', () => ({
  StepStorage: ({ inSettings }: { inSettings?: boolean }) => <div>storage form {inSettings ? 'in settings' : ''}</div>,
}));

import StoragePage from '../page';

const renderPage = () =>
  render(
    <Theme>
      <StoragePage />
    </Theme>,
  );

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  user.isAdmin = true;
  user.isProfileInitialized = true;
});

describe('Settings → Storage', () => {
  it('shows an admin the storage form, as in settings', () => {
    renderPage();
    expect(screen.getByText('storage form in settings')).toBeTruthy();
    expect(replace).not.toHaveBeenCalled();
  });

  it('sends a member back to General and shows them nothing', () => {
    user.isAdmin = false;
    renderPage();
    expect(screen.queryByText(/storage form/)).toBeNull();
    expect(replace).toHaveBeenCalledWith('/workspace/general');
  });

  it('waits for the profile before deciding', () => {
    user.isProfileInitialized = false;
    user.isAdmin = null;
    renderPage();
    expect(screen.queryByText(/storage form/)).toBeNull();
    expect(replace).not.toHaveBeenCalled();
  });
});
