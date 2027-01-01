import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react';
import { clearSessionCache } from '@/lib/api/session-cache';
import { answer, dashboard, result, tile } from './fixtures';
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

  it('is offered to somebody who only reads it, with a button', async () => {
    go('dashboardId=d-1');
    const { id, version, description, definition } = dashboard([tile({ id: 't1' })]);
    api.open.mockResolvedValue({ id, version, description, definition: { ...definition!, queries: undefined }, relation: 'reader', owner: { name: 'Ada', since: null } });
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: `Pin ${definition!.title}` }));
    expect(pinsApi.pin).toHaveBeenCalledWith('dashboard', 'd-1');
    fireEvent.click(await screen.findByRole('button', { name: `Unpin ${definition!.title}` }));
    expect(pinsApi.unpin).toHaveBeenCalledWith('dashboard', 'd-1');
    expect(screen.queryByRole('button', { name: OPEN })).toBeNull();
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
    await waitFor(() => expect(group()).toBeNull());
    expect(pinsApi.unpin).not.toHaveBeenCalled();
  });
});
