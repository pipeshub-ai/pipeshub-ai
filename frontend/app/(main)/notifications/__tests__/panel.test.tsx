import React from 'react';
import { act } from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { en } from '@/lib/__tests__/test-i18n';

const mobile = vi.hoisted(() => ({ value: false }));
vi.mock('next/navigation', () => ({
  usePathname: () => '/chat',
  useSearchParams: () => new URLSearchParams(),
}));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => mobile.value, useIsBelowDesktop: () => mobile.value }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('../api', async (orig) => ({
  ...(await orig<typeof import('../api')>()),
  NotificationsApi: {
    list: vi.fn().mockResolvedValue({ notifications: [], pagination: {}, stats: {} }),
    getStats: vi.fn().mockResolvedValue({ unread: 0 }),
  },
}));

import { NotificationsPanel } from '../panel';
import { NotificationsApi } from '../api';
import { useNotificationStore } from '../store';

beforeEach(() => {
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} unobserve() {} });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  act(() => useNotificationStore.setState({ isPanelOpen: false } as never));
  document.querySelectorAll('[data-test-trigger]').forEach((el) => el.remove());
});

/** An Inbox button outside the panel, as the sidebar header renders it. */
function addTrigger(): HTMLButtonElement {
  const trigger = document.createElement('button');
  trigger.setAttribute('data-ph-notifications-trigger', '');
  trigger.setAttribute('data-test-trigger', '');
  // jsdom has no layout: report a box so the trigger counts as on screen.
  trigger.getClientRects = () => [{}] as unknown as DOMRectList;
  document.body.appendChild(trigger);
  return trigger;
}

describe('NotificationsPanel header', () => {
  it('is one line: the title only, the active filter is not repeated as a subtitle', async () => {
    mobile.value = false;
    act(() => useNotificationStore.setState({ isPanelOpen: true } as never));
    render(<NotificationsPanel />);
    const panel = await screen.findByRole('complementary', { name: en.nav.inbox });
    expect(panel.textContent).toContain(en.nav.inbox);
    const subtitle = Array.from(panel.querySelectorAll('span')).find(
      (el) => el.textContent === en.notifications.filterAll,
    );
    expect(subtitle).toBeUndefined();
  });
});

describe('NotificationsPanel focus', () => {
  it('moves focus into the panel on open and back to the Inbox button on close', async () => {
    mobile.value = false;
    const trigger = addTrigger();
    trigger.focus();
    act(() => useNotificationStore.setState({ isPanelOpen: true } as never));
    render(<NotificationsPanel />);
    const panel = await screen.findByRole('complementary', { name: en.nav.inbox });
    expect(panel.contains(document.activeElement)).toBe(true);

    act(() => useNotificationStore.getState().closePanel());
    expect(document.activeElement).toBe(trigger);
  });

  it('on a phone makes the page behind inert while open, and restores it on close', async () => {
    mobile.value = true;
    const page = document.createElement('div');
    page.setAttribute('data-test-trigger', '');
    document.body.appendChild(page);
    act(() => useNotificationStore.setState({ isPanelOpen: true } as never));
    render(<NotificationsPanel />);
    await screen.findByRole('complementary', { name: en.nav.inbox });
    expect(page.hasAttribute('inert')).toBe(true);

    act(() => useNotificationStore.getState().closePanel());
    expect(page.hasAttribute('inert')).toBe(false);
  });
});

describe('NotificationsPanel Escape with the filter menu open', () => {
  it('first Escape closes only the menu (focus on Filter); the second closes the panel (focus on Inbox)', async () => {
    mobile.value = false;
    const trigger = addTrigger();
    act(() => useNotificationStore.setState({ isPanelOpen: true } as never));
    render(
      <Theme>
        <NotificationsPanel />
      </Theme>,
    );
    await screen.findByRole('complementary', { name: en.nav.inbox });
    const filter = screen.getByRole('button', { name: en.notifications.filter });
    filter.focus();
    fireEvent.keyDown(filter, { key: 'Enter' });
    const menu = await screen.findByRole('menu');

    fireEvent.keyDown(menu, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('menu')).toBeNull());
    expect(useNotificationStore.getState().isPanelOpen).toBe(true);
    await waitFor(() => expect(document.activeElement).toBe(filter));

    fireEvent.keyDown(filter, { key: 'Escape' });
    expect(useNotificationStore.getState().isPanelOpen).toBe(false);
    await waitFor(() => expect(document.activeElement).toBe(trigger));
  });
});

describe('NotificationsPanel load failure', () => {
  it("says the notifications did not load and why: a ProcessedError is not an Error, so its words were dropped", async () => {
    mobile.value = false;
    vi.mocked(NotificationsApi.list).mockRejectedValueOnce({
      type: 'SERVER_ERROR',
      statusCode: 503,
      message: 'Notifications are briefly unavailable while the service restarts',
      requestId: 'req-12',
    });
    act(() => useNotificationStore.setState({ isPanelOpen: true } as never));
    render(<NotificationsPanel />);

    expect(
      await screen.findByText(
        `${en.notifications.loadFailed}. Notifications are briefly unavailable while the service restarts. Reference: req-12`,
      ),
    ).toBeTruthy();
  });
});

describe('NotificationsPanel outside clicks', () => {
  /** A dialog a row opened, portaled to the body as Radix does: its overlay, and the dialog in it. */
  function addDialog(role: 'dialog' | 'alertdialog'): { overlay: HTMLElement; button: HTMLElement } {
    const overlay = document.createElement('div');
    overlay.className = 'rt-BaseDialogOverlay';
    overlay.setAttribute('data-test-trigger', '');
    const dialog = document.createElement('div');
    dialog.setAttribute('role', role);
    const button = document.createElement('button');
    dialog.appendChild(button);
    overlay.appendChild(dialog);
    document.body.appendChild(overlay);
    return { overlay, button };
  }

  it("a click in a dialog a row opened (a Share confirm) keeps the panel open, so the row and its dialog stay", async () => {
    mobile.value = false;
    act(() => useNotificationStore.setState({ isPanelOpen: true } as never));
    render(<NotificationsPanel />);
    await screen.findByRole('complementary', { name: en.nav.inbox });
    for (const role of ['alertdialog', 'dialog'] as const) {
      const { overlay, button } = addDialog(role);
      fireEvent.mouseDown(button);
      fireEvent.mouseDown(overlay);
      expect(useNotificationStore.getState().isPanelOpen, role).toBe(true);
    }
  });

  it("a click in a toast (a row's Undo) keeps the panel open", async () => {
    mobile.value = false;
    const region = document.createElement('div');
    region.setAttribute('data-ph-toast-region', '');
    region.setAttribute('data-test-trigger', '');
    const undo = document.createElement('button');
    region.appendChild(undo);
    document.body.appendChild(region);
    act(() => useNotificationStore.setState({ isPanelOpen: true } as never));
    render(<NotificationsPanel />);
    await screen.findByRole('complementary', { name: en.nav.inbox });
    fireEvent.mouseDown(undo);
    expect(useNotificationStore.getState().isPanelOpen).toBe(true);
  });

  it('a click on the page outside still closes it', async () => {
    mobile.value = false;
    const outside = document.createElement('div');
    outside.setAttribute('data-test-trigger', '');
    document.body.appendChild(outside);
    act(() => useNotificationStore.setState({ isPanelOpen: true } as never));
    render(<NotificationsPanel />);
    await screen.findByRole('complementary', { name: en.nav.inbox });
    fireEvent.mouseDown(outside);
    expect(useNotificationStore.getState().isPanelOpen).toBe(false);
  });
});
