import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, screen } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));

import { StoredSettingsBanner } from '../stored-settings-banner';
import { useUserStore } from '@/lib/store/user-store';

const signInAs = (isAdmin: boolean) =>
  useUserStore.setState({ profile: { userId: 'u1', isAdmin } as never, isProfileInitialized: true } as never);

afterEach(cleanup);

describe('StoredSettingsBanner', () => {
  it('tells an admin to restore SECRET_KEY, and a member to ask their admin', () => {
    installBrowserShims();
    signInAs(false);
    const { unmount } = renderInTheme(<StoredSettingsBanner kind="unreadable" />);
    expect(screen.getByTestId('stored-settings-banner').textContent).toContain('Ask your admin');
    unmount();
    signInAs(true);
    renderInTheme(<StoredSettingsBanner kind="unreadable" />);
    expect(screen.getByTestId('stored-settings-banner').textContent).toContain('restore that key');
  });

  it('says the stored settings cannot be read and to check SECRET_KEY', () => {
    installBrowserShims();
    renderInTheme(<StoredSettingsBanner kind="unreadable" />);
    expect(screen.getByTestId('stored-settings-banner').textContent).toContain("can't be read");
    expect(screen.getByTestId('stored-settings-banner').textContent).toContain('SECRET_KEY');
  });

  it('says someone else changed it, on a conflict', () => {
    installBrowserShims();
    renderInTheme(<StoredSettingsBanner kind="conflict" />);
    expect(screen.getByTestId('stored-settings-banner').textContent).toContain('Someone else changed this');
  });

  it('renders nothing when there is no error', () => {
    installBrowserShims();
    renderInTheme(<StoredSettingsBanner kind={null} />);
    expect(screen.queryByTestId('stored-settings-banner')).toBeNull();
  });

  it('offers "Replace stored settings" only for an unreadable error and only when the page supports it', () => {
    installBrowserShims();
    const onReplace = vi.fn();
    const { rerender } = renderInTheme(<StoredSettingsBanner kind="unreadable" onReplace={onReplace} />);
    fireEvent.click(screen.getByTestId('stored-settings-replace'));
    expect(onReplace).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId('stored-settings-banner').textContent).toContain('Replace stored settings');

    rerender(<StoredSettingsBanner kind="unreadable" />);
    expect(screen.queryByTestId('stored-settings-replace')).toBeNull();
    rerender(<StoredSettingsBanner kind="conflict" onReplace={onReplace} />);
    expect(screen.queryByTestId('stored-settings-replace')).toBeNull();
  });
});
