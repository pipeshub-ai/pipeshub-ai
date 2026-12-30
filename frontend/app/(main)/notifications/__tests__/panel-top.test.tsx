import React from 'react';
import { act } from 'react';
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';

vi.mock('next/navigation', () => ({
  usePathname: () => '/chat',
  useSearchParams: () => new URLSearchParams(),
}));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
const rows = vi.hoisted(() => [
  { _id: 'n1', type: 'asked', title: 'Asked of you', message: '', status: 'unread', createdAt: '2026-12-12T09:00:00.000Z' },
  { _id: 'n2', type: 'other', title: 'Something happened', message: '', status: 'unread', createdAt: '2026-12-12T08:00:00.000Z' },
]);
vi.mock('../api', async (orig) => ({
  ...(await orig<typeof import('../api')>()),
  NotificationsApi: {
    list: vi.fn().mockResolvedValue({ notifications: rows, pagination: {}, stats: {} }),
    getStats: vi.fn().mockResolvedValue({ unread: 2 }),
  },
}));
// An extension's rows: a section above the list, standing for the row it hides.
vi.mock('@/config', async (orig) => ({
  ...(await orig<typeof import('@/config')>()),
  notificationExtension: {
    usePanelRows: () => ({
      decorate: () => null,
      extraAction: () => null,
      top: <section data-testid="panel-top">Needs you</section>,
      hidden: (n: { type: string }) => n.type === 'asked',
    }),
    useSocketEffects: () => {},
    onSocketConnect: () => {},
    onForceLogout: () => {},
    onMissedNotifications: () => {},
    onUnreadAtStart: () => {},
  },
}));

import { NotificationsPanel } from '../panel';
import { useNotificationStore } from '../store';

beforeEach(() => {
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} unobserve() {} });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  act(() => useNotificationStore.setState({ isPanelOpen: false, listFilter: 'all' } as never));
});

describe("the Inbox panel's section from the extension", () => {
  it('shows above the list, and the row it stands for is left out of the list', async () => {
    act(() => useNotificationStore.setState({ isPanelOpen: true } as never));
    render(<NotificationsPanel />);
    expect(await screen.findByTestId('panel-top')).toBeTruthy();
    await waitFor(() => expect(screen.getByText('Something happened')).toBeTruthy());
    expect(screen.queryByText('Asked of you')).toBeNull();
  });

  it('is not shown in Archived', async () => {
    act(() => useNotificationStore.setState({ isPanelOpen: true } as never));
    render(<NotificationsPanel />);
    await screen.findByTestId('panel-top');
    act(() => useNotificationStore.setState({ listFilter: 'archived' } as never));
    await waitFor(() => expect(screen.queryByTestId('panel-top')).toBeNull());
  });
});
