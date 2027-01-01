import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react';
import { usePinsStore } from '@/app/components/pins';
import { clearSessionCache } from '@/lib/api/session-cache';
import { answer, dashboard, failure, result, tile } from './fixtures';
import { go } from './navigation';
import { pinsApi } from './pins';
import { renderPage, switchOn } from './setup-page';

vi.mock('next/navigation', async () => (await import('./navigation')).navigation);
vi.mock('@/app/components/pins/api', async () => (await import('./pins')).pinsModule);

const api = vi.hoisted(() => ({ capabilities: vi.fn(), list: vi.fn(), open: vi.fn(), results: vi.fn(), remove: vi.fn() }));
vi.mock('../api', () => ({ DashboardsApi: api }));

const OPEN = 'Options for this dashboard';
const PINNED = { kind: 'dashboard', id: 'd-1', title: 'Overdue', pinnedAt: '2026-05-01T00:00:00.000Z' };
const group = () => screen.queryByRole('region', { name: 'Pinned files and dashboards' });

beforeEach(() => {
  switchOn();
  api.capabilities.mockResolvedValue({ available: true, reasons: [] });
  api.list.mockResolvedValue({ items: [{ id: 'd-1', title: 'Overdue', savedAt: new Date().toISOString(), relation: 'owner', readers: 0 }], pagination: { page: 1, limit: 25, totalCount: 1, totalPages: 1 } });
  api.open.mockResolvedValue(dashboard([tile({ id: 't1' })]));
  api.results.mockResolvedValue(answer([result('t1')]));
  api.remove.mockResolvedValue(undefined);
  pinsApi.list.mockResolvedValue({ items: [], incomplete: false });
});

afterEach(() => {
  cleanup();
  clearSessionCache();
  vi.clearAllMocks();
});

async function choose(menu: string, action: string) {
  const trigger = await screen.findByRole('button', { name: menu });
  trigger.focus();
  fireEvent.keyDown(trigger, { key: 'Enter' });
  fireEvent.click(await screen.findByRole('menuitem', { name: action }));
}

describe('pinning a dashboard', () => {
  it('is offered on its page, and taking the pin away again', async () => {
    go('dashboardId=d-1');
    renderPage();
    await screen.findByRole('button', { name: OPEN });
    await waitFor(() => expect(pinsApi.list).toHaveBeenCalled());
    await choose(OPEN, 'Pin');
    expect(pinsApi.pin).toHaveBeenCalledWith('dashboard', 'd-1');
    await choose(OPEN, 'Unpin');
    expect(pinsApi.unpin).toHaveBeenCalledWith('dashboard', 'd-1');
  });

  it('has its place from the start, so that nothing in an open menu moves when the pins come', async () => {
    let arrive: (pins: { items: object[]; incomplete: boolean }) => void = () => undefined;
    pinsApi.list.mockReturnValue(new Promise((resolve) => { arrive = resolve; }));
    go('dashboardId=d-1');
    renderPage();
    fireEvent.keyDown(await screen.findByRole('button', { name: OPEN }), { key: 'Enter' });
    await screen.findByRole('menu');
    const entries = () => screen.getAllByRole('menuitem').map((entry) => [entry.textContent!.replace(/^[a-z_]+/, ''), entry.getAttribute('aria-disabled') === 'true']);
    const before = entries();
    expect(before).toContainEqual(['Pin', true]);
    fireEvent.click(screen.getByRole('menuitem', { name: 'Pin' }));
    expect(pinsApi.pin, 'nobody knows yet whether it is pinned').not.toHaveBeenCalled();
    await act(async () => arrive({ items: [PINNED], incomplete: false }));
    expect(entries()).toEqual(before.map(([name, off]) => (name === 'Pin' ? ['Unpin', false] : [name, off])));
  });

  it('is offered to somebody who only reads it, with a button', async () => {
    go('dashboardId=d-1');
    const { id, version, description, definition } = dashboard([tile({ id: 't1' })]);
    api.open.mockResolvedValue({ id, version, description, definition: { ...definition!, queries: undefined }, relation: 'reader', owner: { name: 'Ada', since: null } });
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: `Pin ${definition!.title}` }));
    expect(pinsApi.pin).toHaveBeenCalledWith('dashboard', 'd-1');
    fireEvent.click(await screen.findByRole('button', { name: `Unpin ${definition!.title}` }));
    expect(pinsApi.unpin).toHaveBeenCalledWith('dashboard', 'd-1');
    fireEvent.keyDown(screen.getByRole('button', { name: OPEN }), { key: 'Enter' });
    await screen.findByRole('menu');
    expect(screen.queryByRole('menuitem', { name: /[Pp]in$/ })).toBeNull();
  });

  it('shows it above the list, and the keyboard goes to the list when the last pin is taken away', async () => {
    go('');
    pinsApi.list.mockResolvedValue({ items: [PINNED], incomplete: false });
    renderPage();
    await waitFor(() => expect(group()).toBeTruthy());
    fireEvent.click(within(group()!).getByRole('button', { name: 'Unpin Overdue' }));
    expect(group()).toBeNull();
    expect(document.activeElement?.getAttribute('aria-label')).toBe('Dashboards');
  });

  it('a deleted dashboard leaves the pins with its row', async () => {
    go('');
    pinsApi.list.mockResolvedValue({ items: [PINNED], incomplete: false });
    renderPage();
    await waitFor(() => expect(group()).toBeTruthy());
    await choose('More options for Overdue', 'Delete');
    fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Delete' }));
    // While the question is open the page behind it has no roles, and the group would be "gone" whatever happened.
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
    await screen.findByRole('button', { name: 'More options for Overdue' });
    expect(group()).toBeNull();
    expect(usePinsStore.getState().items).toEqual([]);
    expect(pinsApi.unpin).not.toHaveBeenCalled();
  });

  it.each([
    ['opened by its pin', () => { api.open.mockRejectedValue(failure(404)); }, []],
    ['open while that happens', () => { api.results.mockRejectedValue(failure(403)); }, []],
    ['only not to be read just now', () => { api.open.mockRejectedValue(failure(503)); }, ['d-1']],
  ])('one that may not be opened any more leaves the pins with its page: %s', async (_when, closed, left) => {
    pinsApi.list.mockResolvedValue({ items: [PINNED], incomplete: false });
    await usePinsStore.getState().load();
    closed();
    go('dashboardId=d-1');
    renderPage();
    await screen.findByText(left.length ? "Couldn't load this dashboard" : "You can't open this any more.");
    expect(usePinsStore.getState().items?.map((item) => item.id)).toEqual(left);
    expect(pinsApi.unpin).not.toHaveBeenCalled();
  });
});
