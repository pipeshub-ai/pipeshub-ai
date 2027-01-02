import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react';
import { clearSessionCache, onSessionEnd } from '@/lib/api/session-cache';
import { useToastStore } from '@/lib/store/toast-store';
import type { DashboardList } from '../types';
import { answer, dashboard, deferred, failure, result, tile } from './fixtures';
import { address, go, router } from './navigation';
import { renderPage, switchOn } from './setup-page';

vi.mock('next/navigation', async () => (await import('./navigation')).navigation);
vi.mock('@/app/components/pins/api', async () => (await import('./pins')).pinsModule);

const api = vi.hoisted(() => ({ capabilities: vi.fn(), list: vi.fn(), open: vi.fn(), results: vi.fn(), remove: vi.fn() }));
vi.mock('../api', () => ({ DashboardsApi: api }));

const listed = (...titles: string[]): DashboardList => ({
  items: titles.map((title) => ({ id: `id-${title}`, title, savedAt: new Date().toISOString(), relation: 'owner' as const })),
  pagination: { page: 1, limit: 25, totalCount: titles.length, totalPages: 1 },
});

beforeEach(() => {
  switchOn();
  go('');
  api.capabilities.mockResolvedValue({ available: true, reasons: [] });
  api.list.mockResolvedValue(listed('Overdue', 'Releases'));
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  useToastStore.setState({ toasts: [] });
});

function opensOne() {
  api.open.mockResolvedValue(dashboard([tile({ id: 't1' })]));
  api.results.mockResolvedValue(answer([result('t1')]));
}

const toasts = () => useToastStore.getState().toasts.map((t) => `${t.variant}:${t.title}`);

async function chooseDelete(name: string) {
  const trigger = await screen.findByRole('button', { name });
  trigger.focus();
  fireEvent.keyDown(trigger, { key: 'Enter' });
  fireEvent.click(within(await screen.findByRole('menu')).getByRole('menuitem', { name: /Delete$/ }));
  return screen.findByRole('alertdialog');
}

describe('the list of dashboards', () => {
  it('links to each one', async () => {
    renderPage();
    const link = await screen.findByRole('link', { name: 'Overdue' });
    expect(link.getAttribute('href')).toMatch(/^\/dashboards\/?\?dashboardId=id-Overdue$/);
    expect(api.list.mock.calls.map(([params]) => params)).toEqual([{ search: undefined, page: 1, limit: 25 }]);
  });

  it('searches once the person stops typing, and keeps the words out of the address', async () => {
    renderPage();
    const box = await screen.findByRole('textbox', { name: 'Search dashboards' });
    api.list.mockResolvedValue(listed());
    for (const value of ['o', 'ov', 'ove']) fireEvent.change(box, { target: { value } });
    expect(await screen.findByText('No dashboards match your search')).toBeTruthy();
    expect(api.list.mock.calls.map(([params]) => params.search)).toEqual([undefined, 'ove']);
    expect(address.params.toString()).toBe('');
    expect(router.replace).not.toHaveBeenCalled();
  });

  it('shows the newest answer, whichever comes last', async () => {
    renderPage();
    const box = await screen.findByRole('textbox', { name: 'Search dashboards' });
    const slow = deferred<DashboardList>();
    api.list.mockImplementation((params: { search?: string }) => (params.search === 'ab' ? slow.promise : Promise.resolve(listed('Newest'))));
    fireEvent.change(box, { target: { value: 'ab' } });
    await waitFor(() => expect(api.list).toHaveBeenCalledTimes(2));
    fireEvent.change(box, { target: { value: 'abc' } });
    expect(await screen.findByRole('link', { name: 'Newest' })).toBeTruthy();
    await act(async () => slow.resolve(listed('Older')));
    expect(screen.queryByRole('link', { name: 'Older' })).toBeNull();
  });

  it('says that there are none, and that they could not be loaded', async () => {
    api.list.mockResolvedValue(listed());
    renderPage();
    expect(await screen.findByText('No dashboards yet')).toBeTruthy();
    cleanup();
    api.list.mockRejectedValue(failure(500));
    renderPage();
    expect(await screen.findByText("Couldn't load your dashboards")).toBeTruthy();
    api.list.mockResolvedValue(listed('Overdue'));
    fireEvent.click(screen.getByRole('button', { name: /Try again$/ }));
    expect(await screen.findByRole('link', { name: 'Overdue' })).toBeTruthy();
  });

  it('is empty at once when the session ends', async () => {
    renderPage();
    await screen.findByRole('link', { name: 'Overdue' });
    // The switch stays on, so that the list itself has to go and not only the page around it.
    const keep = onSessionEnd(switchOn);
    act(() => clearSessionCache());
    keep();
    expect(document.body.textContent).not.toContain('Overdue');
  });
});

describe('deleting', () => {
  it('asks first, and does nothing on cancel', async () => {
    renderPage();
    const dialog = await chooseDelete('More options for Overdue');
    expect(within(dialog).getByText('"Overdue" and its earlier versions will be permanently deleted.')).toBeTruthy();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
    expect(api.remove).not.toHaveBeenCalled();
  });

  it.each([
    ['the list', '', 'More options for Overdue'],
    ['its own page', 'dashboardId=d-1', 'Options for this dashboard'],
  ])('gives the keyboard back to the menu it came from, after Cancel and after Escape (%s)', async (_name, query, menu) => {
    opensOne();
    go(query);
    renderPage();
    for (const leave of [
      (dialog: HTMLElement) => fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' })),
      (dialog: HTMLElement) => fireEvent.keyDown(dialog, { key: 'Escape' }),
    ]) {
      leave(await chooseDelete(menu));
      await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
      await waitFor(() => expect(document.activeElement?.getAttribute('aria-label')).toBe(menu));
    }
  });

  it.each([
    ['deleted', () => api.remove.mockResolvedValue(undefined)],
    ['already gone', () => api.remove.mockRejectedValue(failure(404))],
  ])('takes the row away (%s) and keeps the focus in the list', async (_name, arrange) => {
    arrange();
    renderPage();
    const dialog = await chooseDelete('More options for Overdue');
    api.list.mockResolvedValue(listed('Releases'));
    fireEvent.click(within(dialog).getByRole('button', { name: 'Delete' }));
    await waitFor(() => expect(screen.queryByRole('link', { name: 'Overdue' })).toBeNull());
    expect(api.remove).toHaveBeenCalledWith('id-Overdue');
    expect(toasts()).toEqual(['success:Dashboard deleted']);
    await waitFor(() => expect(document.activeElement?.getAttribute('aria-label')).toBe('Dashboards'));
  });

  it('keeps the row when the server refuses', async () => {
    api.remove.mockRejectedValue(failure(500));
    renderPage();
    const dialog = await chooseDelete('More options for Overdue');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Delete' }));
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
    expect(screen.getByRole('link', { name: 'Overdue' })).toBeTruthy();
    // In our words: the server's can hold a word of the dashboard.
    expect(toasts()).toEqual(['error:The dashboard could not be deleted. Try again.']);
  });

  it('from its own page goes back to the list', async () => {
    go('dashboardId=d-1');
    opensOne();
    api.remove.mockResolvedValue(undefined);
    renderPage();
    const dialog = await chooseDelete('Options for this dashboard');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Delete' }));
    await waitFor(() => expect(router.replace).toHaveBeenCalledWith('/dashboards/'));
    expect(api.remove).toHaveBeenCalledWith('d-1');
  });

  it.each([
    ['another dashboard', '/dashboards/?dashboardId=d-2', false],
    ['another page', '/chat/', false],
    ['the closed page of the same one', '/dashboards/?dashboardId=d-1', true],
  ])('that ends late goes back to the list only from the dashboard it deleted: the person is on %s', async (_name, now, goes) => {
    go('dashboardId=d-1');
    opensOne();
    const late = deferred<void>();
    api.remove.mockReturnValue(late.promise);
    renderPage();
    const dialog = await chooseDelete('Options for this dashboard');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Delete' }));
    // The page of the dashboard is gone before the answer comes: left, or closed by a refusal.
    cleanup();
    window.history.replaceState(null, '', now);
    await act(async () => late.resolve());
    expect(toasts()).toEqual(['success:Dashboard deleted']);
    expect(router.replace.mock.calls).toEqual(goes ? [['/dashboards/']] : []);
  });
});
