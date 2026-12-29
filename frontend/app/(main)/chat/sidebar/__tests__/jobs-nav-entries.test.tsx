import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, screen } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installMemoryStorage } from '@/lib/api/__tests__/sse-response';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';

/**
 * CJ-4 (D6, §4.3, §9): the sidebar's one Tasks entry for the Needs you and Jobs page, with the server's count as an
 * amber badge, named in words, hidden at 0 while the entry stays; and the phone menu button's dot.
 */

installMemoryStorage();

const nav = vi.hoisted(() => ({ pathname: '/chat/', params: new URLSearchParams() }));
vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), back: vi.fn(), prefetch: vi.fn() }),
  useSearchParams: () => nav.params,
  usePathname: () => nav.pathname,
}));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
const mobile = vi.hoisted(() => ({ value: false }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => mobile.value, useIsBelowDesktop: () => mobile.value }));

const { JobsNavEntries } = await import('../jobs-nav-entries');
const { MobileMenuButton } = await import('@/app/(main)/components/mobile-menu-button');
const { useFeatureFlagsStore } = await import('@/lib/store/feature-flags-store');
const { useMobileSidebarStore } = await import('@/lib/store/mobile-sidebar-store');
const { EMPTY_COUNTS, takeCounts, useInboxStore } = await import('@/lib/harness-jobs/inbox-store');

const waiting = (n: number) => act(() => takeCounts({ ...EMPTY_COUNTS, waiting: n, badge: n }));

beforeEach(() => {
  installBrowserShims();
  mobile.value = false;
  nav.pathname = '/chat/';
  nav.params = new URLSearchParams();
  useFeatureFlagsStore.setState({ agentHarness: { useHarness: true, harnessOn: true } } as never);
  useInboxStore.setState({ counts: EMPTY_COUNTS, countsKnown: false });
});

afterEach(() => cleanup());

describe('the Tasks entry', () => {
  it('is one entry in place of Needs you and Jobs, opening the Jobs tab with no badge at 0', () => {
    renderInTheme(<JobsNavEntries />);
    expect(screen.getAllByRole('link')).toHaveLength(1);
    expect(screen.getByRole('link', { name: 'Tasks' }).getAttribute('href')).toBe('/jobs?view=all');
    expect(screen.queryByRole('link', { name: /Needs you/ })).toBeNull();
    expect(screen.queryByRole('link', { name: /^Jobs/ })).toBeNull();
    expect(screen.queryByTestId('needs-you-badge')).toBeNull();
  });

  it('shows the server’s count as a badge named in words, live, opens on Needs you while it waits, and drops it at 0', () => {
    renderInTheme(<JobsNavEntries />);
    waiting(3);
    const badge = screen.getByTestId('needs-you-badge');
    expect(badge.getAttribute('aria-label')).toBe('3 things need you');
    expect(badge.textContent).toBe('3');
    expect(screen.getByRole('link', { name: /^Tasks/ }).getAttribute('href')).toBe('/jobs?view=needs-you');
    waiting(1);
    expect(screen.getByTestId('needs-you-badge').getAttribute('aria-label')).toBe('1 thing needs you');
    waiting(0);
    expect(screen.queryByTestId('needs-you-badge')).toBeNull();
    expect(screen.getByRole('link', { name: 'Tasks' }).getAttribute('href')).toBe('/jobs?view=all');
  });

  it('CJ14-FU-1: shows the server’s working count in words, quiet, hidden at 0 and when the server sends none', () => {
    renderInTheme(<JobsNavEntries />);
    expect(screen.queryByTestId('working-jobs-count')).toBeNull();
    act(() => takeCounts({ ...EMPTY_COUNTS, working: 2 }));
    const count = screen.getByTestId('working-jobs-count');
    expect(count.textContent).toBe('2');
    expect(count.getAttribute('aria-label')).toBe('2 jobs working');
    expect(count.style.color).toBe('var(--text-secondary)');
    act(() => takeCounts({ ...EMPTY_COUNTS, working: 1 }));
    expect(screen.getByTestId('working-jobs-count').getAttribute('aria-label')).toBe('1 job working');
    act(() => takeCounts({ ...EMPTY_COUNTS, working: 0 }));
    expect(screen.queryByTestId('working-jobs-count')).toBeNull();
    act(() => takeCounts({ ...EMPTY_COUNTS, working: 3 }));
    act(() => takeCounts(EMPTY_COUNTS));
    expect(screen.queryByTestId('working-jobs-count'), 'a server without `working` shows none').toBeNull();
  });

  it('shows only the amber count while something waits, not the working count too', () => {
    renderInTheme(<JobsNavEntries />);
    act(() => takeCounts({ ...EMPTY_COUNTS, waiting: 2, badge: 2, working: 4 }));
    expect(screen.getByTestId('needs-you-badge').textContent).toBe('2');
    expect(screen.queryByTestId('working-jobs-count')).toBeNull();
  });

  it('is the current entry on either tab of the page', () => {
    nav.pathname = '/jobs/';
    for (const view of ['all', 'needs-you']) {
      nav.params = new URLSearchParams(`view=${view}`);
      renderInTheme(<JobsNavEntries />);
      expect(screen.getByRole('link', { name: 'Tasks' }).style.backgroundColor).toBe('var(--fill-muted)');
      cleanup();
    }
    nav.pathname = '/chat/';
    renderInTheme(<JobsNavEntries />);
    expect(screen.getByRole('link', { name: 'Tasks' }).style.backgroundColor).toBe('transparent');
  });

  it('closes the phone sidebar when tapped', () => {
    mobile.value = true;
    const close = vi.fn();
    useMobileSidebarStore.setState({ close } as never);
    renderInTheme(<JobsNavEntries />);
    act(() => screen.getByRole('link', { name: 'Tasks' }).click());
    expect(close).toHaveBeenCalled();
  });

  it('is not there while the harness is off (D1: no dead links)', () => {
    useFeatureFlagsStore.setState({ agentHarness: { useHarness: false, harnessOn: false } } as never);
    renderInTheme(<JobsNavEntries />);
    expect(screen.queryByRole('link', { name: 'Tasks' })).toBeNull();
  });

  it('stays while new runs are stopped and the harness is on for the org (ADR-OPS-08)', () => {
    useFeatureFlagsStore.setState({ agentHarness: { useHarness: false, reason: 'kill_switch', harnessOn: true } } as never);
    renderInTheme(<JobsNavEntries />);
    expect(screen.getByRole('link', { name: 'Tasks' })).toBeTruthy();
  });
});

describe('the phone menu button', () => {
  beforeEach(() => {
    mobile.value = true;
    useMobileSidebarStore.setState({ registeredCount: 1 });
  });

  it('gets an amber dot and says how many things need you while something waits', () => {
    renderInTheme(<MobileMenuButton />);
    expect(screen.queryByTestId('menu-needs-you-dot')).toBeNull();
    expect(screen.getByRole('button', { name: 'Open sidebar' })).toBeTruthy();
    waiting(2);
    expect(screen.getByTestId('menu-needs-you-dot')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Open sidebar, 2 things need you' })).toBeTruthy();
    waiting(0);
    expect(screen.queryByTestId('menu-needs-you-dot')).toBeNull();
  });
});
