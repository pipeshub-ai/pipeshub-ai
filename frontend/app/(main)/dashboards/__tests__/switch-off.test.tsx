import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { LibraryViews } from '@/app/components/library-views';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { useUserStore } from '@/lib/store/user-store';
import { failure } from './fixtures';
import { go } from './navigation';
import { renderPage, switchOn } from './setup-page';

vi.mock('next/navigation', async () => (await import('./navigation')).navigation);
vi.mock('@/app/components/pins/api', async () => (await import('./pins')).pinsModule);

const api = vi.hoisted(() => ({ capabilities: vi.fn(), list: vi.fn(), open: vi.fn(), results: vi.fn(), remove: vi.fn() }));
vi.mock('../api', () => ({ DashboardsApi: api }));

const flags = (state: Record<string, unknown>) => act(() => useFeatureFlagsStore.setState(state as never));
const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 0)); });

beforeEach(() => {
  go('');
  api.capabilities.mockResolvedValue({ available: true, reasons: [] });
  api.list.mockResolvedValue({ items: [], pagination: { page: 1, limit: 25, totalCount: 0, totalPages: 0 } });
});

afterEach(() => {
  cleanup();
  Object.values(api).forEach((mock) => mock.mockReset());
  useFeatureFlagsStore.setState(useFeatureFlagsStore.getInitialState(), true);
  useUserStore.setState(useUserStore.getInitialState(), true);
});

const nothingAsked = () => Object.values(api).forEach((mock) => expect(mock).not.toHaveBeenCalled());

describe('while dashboards are off', () => {
  it.each([
    ['off', { flags: { ENABLE_DASHBOARDS: false }, readFailed: false }],
    ['not known to this server', { flags: {}, readFailed: false }],
    ['unreadable', { flags: {}, readFailed: true }],
    ['not a plain yes', { flags: { ENABLE_DASHBOARDS: 'true' }, readFailed: false }],
  ])('the address is one that does not exist (%s)', async (_name, state) => {
    flags(state);
    for (const query of ['', 'dashboardId=d-1']) {
      go(query);
      renderPage();
      await settle();
      expect(screen.getByText('Page not found')).toBeTruthy();
      expect(document.body.textContent).not.toMatch(/dashboard/i);
      cleanup();
    }
    nothingAsked();
  });

  it('asks and says nothing before the switch is read', async () => {
    flags({ flags: null });
    renderPage();
    await settle();
    expect(document.body.textContent).toBe('');
    nothingAsked();
  });

  it('All artifacts has no second view', () => {
    flags({ flags: { ENABLE_DASHBOARDS: false }, readFailed: false });
    render(<Theme><LibraryViews current="files" /></Theme>);
    expect(screen.queryByRole('navigation')).toBeNull();
  });
});

describe('while dashboards are on', () => {
  it('All artifacts has files and dashboards beside each other', () => {
    act(switchOn);
    render(<Theme><LibraryViews current="files" /></Theme>);
    expect(screen.getAllByRole('link').map((l) => [l.textContent, l.getAttribute('href')!.replace(/\/$/, ''), l.getAttribute('aria-current')])).toEqual([
      ['Files', '/artifacts', 'page'],
      ['Dashboards', '/dashboards', null],
    ]);
  });

  it.each([
    ['the server says so', () => api.capabilities.mockResolvedValue({ available: false, reasons: ['switched_off', 'made_up'] })],
    ['the server has no such route', () => api.capabilities.mockRejectedValue(failure(404))],
  ])('a workspace that cannot serve them gets one page, not one tile (%s)', async (_name, arrange) => {
    arrange();
    act(switchOn);
    go('dashboardId=d-1');
    renderPage();
    await settle();
    expect(screen.getByText('Dashboards are not available in this workspace yet.')).toBeTruthy();
    expect(screen.queryByText('What is missing:')).toBeNull();
    expect(api.open).not.toHaveBeenCalled();
  });

  it('an administrator is told what is missing', async () => {
    api.capabilities.mockResolvedValue({ available: false, reasons: ['switched_off', 'made_up'] });
    act(switchOn);
    act(() => useUserStore.setState({ profile: { isAdmin: true } } as never));
    renderPage();
    await settle();
    expect(screen.getByText('What is missing:')).toBeTruthy();
    expect(screen.getAllByRole('listitem').map((l) => l.textContent)).toEqual(['Exact record queries are turned off in Labs.']);
  });

  it('a check that failed does not take the page away', async () => {
    api.capabilities.mockRejectedValue(failure(500));
    act(switchOn);
    renderPage();
    await settle();
    expect(await screen.findByText('No dashboards yet')).toBeTruthy();
  });
});
