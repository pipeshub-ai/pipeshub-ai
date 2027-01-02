import React from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, screen, waitFor, within } from '@testing-library/react';
import { renderWithCache, source } from './fixtures';

const http = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() }));
vi.mock('@/lib/api', () => ({ apiClient: http }));
const nav = vi.hoisted(() => ({ push: vi.fn(), replace: vi.fn(), params: new URLSearchParams() }));
vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: nav.push, replace: nav.replace }),
  useSearchParams: () => nav.params,
}));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/config', () => ({
  PermissionLockIcon: () => <span data-testid="permission-lock" />,
  useUserPermission: () => true,
}));
const person = vi.hoisted(() => ({ name: 'Ada Admin' as string | null }));
vi.mock('@/lib/hooks/use-user-directory-entry', () => ({
  useUserDirectoryEntry: (id?: string) => (id && person.name ? { userId: id, name: person.name } : null),
}));

import { CustomSourcePage } from '../custom-source-page';
import { formatDate } from '@/lib/utils/formatters';
import { listsFewerThanOverview, parseAllRecordsParams, parseOverviewCount } from '@/app/(main)/knowledge-base/url-params';

const MADE = Date.UTC(2026, 10, 3, 12);
const USED = Date.UTC(2026, 11, 20, 9, 30);
let credentials: unknown[];
let counts: Record<string, unknown>;
beforeEach(() => {
  person.name = 'Ada Admin';
  credentials = [{ clientId: 'c1', createdAt: USED - 1000, lastUsedAt: null }];
  counts = { total: 9, indexed: 5, indexing: 2, failed: 1, indexingStatus: {} };
  nav.push.mockReset();
  nav.params = new URLSearchParams('connectorType=Custom+Source');
  http.put.mockReset();
  http.get.mockReset();
  http.get.mockImplementation(async (url: string) => {
    if (url === '/api/v1/connectors')
      return { data: { connectors: [source({ createdBy: 'u1', createdAtTimestamp: MADE })] } };
    if (url.endsWith('/credentials')) return { data: { credentials } };
    if (url.endsWith('/progress')) return { data: { data: { recordCounts: counts } } };
    if (url.endsWith('/settings')) return { data: { reopenNeeded: false } };
    if (url.endsWith('/problems')) return { data: { problems: [], nextCursor: null } };
    return { data: { heldEmails: [], nextCursor: null } };
  });
});

const list = () => renderWithCache(<CustomSourcePage enabled switchKnown />);
const detail = () => {
  nav.params = new URLSearchParams('connectorType=Custom+Source&sourceId=src-1');
  return list();
};
const card = () => screen.findByTestId('custom-source-card-src-1');
const lastPush = () => new URL(nav.push.mock.calls.at(-1)![0] as string, 'http://x').searchParams;

describe('a custom source card', () => {
  it('says who made it, when and what it holds', async () => {
    list();
    const c = within(await card());
    expect(await c.findByText('Ada Admin')).toBeTruthy();
    expect(c.getByText(formatDate(MADE))).toBeTruthy();
    expect(await c.findByText('9 total, 5 indexed, 2 waiting, 1 failed')).toBeTruthy();
    expect(c.getByRole('button', { name: 'Action needed' })).toBeTruthy();
  });

  it('asks for action when it has no credential', async () => {
    counts = { total: 0, indexed: 0, indexing: 0, failed: 0, indexingStatus: {} };
    credentials = [];
    list();
    expect(await within(await card()).findByRole('button', { name: 'Action needed' })).toBeTruthy();
  });

  it('does not ask for a credential while custom sources are turned off, as none can be created', async () => {
    counts = { total: 0, indexed: 0, indexing: 0, failed: 0, indexingStatus: {} };
    credentials = [];
    renderWithCache(<CustomSourcePage enabled={false} switchKnown />);
    const c = within(await card());
    await c.findByText('0 total, 0 indexed, 0 waiting, 0 failed');
    await waitFor(() => expect(http.get.mock.calls.some(([u]) => String(u).endsWith('/credentials'))).toBe(true));
    await act(async () => {});
    expect(c.queryByRole('button', { name: 'Action needed' })).toBeNull();
  });

  it('does not save a name while a word is still being composed', async () => {
    http.put.mockResolvedValue({ data: {} });
    list();
    const c = within(await card());
    fireEvent.click(c.getByText('CRM notes'));
    const field = c.getByRole('textbox');
    fireEvent.change(field, { target: { value: 'CRM にほ' } });
    fireEvent.keyDown(field, { key: 'Enter', isComposing: true });
    // Safari's confirming Enter: no longer composing, but with the input method's key code.
    fireEvent.keyDown(field, { key: 'Enter', keyCode: 229 });
    expect(http.put).not.toHaveBeenCalled();
    fireEvent.keyDown(field, { key: 'Enter' });
    await waitFor(() => expect(http.put).toHaveBeenCalledTimes(1));
  });

  it('says what its name does, and takes the focus back after Enter or Escape', async () => {
    http.put.mockResolvedValue({ data: {} });
    list();
    const c = within(await card());
    const name = () => c.getByRole('button', { name: /^CRM/, description: 'Rename' });
    fireEvent.keyDown(name(), { key: 'Enter' });
    fireEvent.keyDown(c.getByRole('textbox'), { key: 'Escape' });
    await waitFor(() => expect(document.activeElement).toBe(name()));

    fireEvent.keyDown(name(), { key: 'Enter' });
    fireEvent.change(c.getByRole('textbox'), { target: { value: 'CRM notes 2' } });
    fireEvent.keyDown(c.getByRole('textbox'), { key: 'Enter' });
    await waitFor(() => expect(c.queryByRole('textbox')).toBeNull());
    expect(document.activeElement).toBe(name());
  });

  it('shows the saved name even when the list cannot be read again', async () => {
    http.put.mockResolvedValue({ data: {} });
    list();
    const c = within(await card());
    fireEvent.click(c.getByText('CRM notes'));
    fireEvent.change(c.getByRole('textbox'), { target: { value: 'Tickets' } });
    const answer = http.get.getMockImplementation()!;
    http.get.mockImplementation(async (url: string) => {
      if (url === '/api/v1/connectors') throw new Error('down');
      return answer(url);
    });
    fireEvent.keyDown(c.getByRole('textbox'), { key: 'Enter' });
    await waitFor(() => expect(c.queryByRole('textbox')).toBeNull());
    expect(await c.findByRole('button', { name: 'Tickets' })).toBeTruthy();
  });

  it('leaves the focus alone when the name is saved by going elsewhere', async () => {
    list();
    const c = within(await card());
    fireEvent.click(c.getByText('CRM notes'));
    fireEvent.blur(c.getByRole('textbox'));
    await waitFor(() => expect(c.queryByRole('textbox')).toBeNull());
    expect(document.activeElement).toBe(document.body);
  });

  it.each([
    ['/credentials', 'Credential'],
    ['/progress', 'Records'],
  ])('says so when %s could not be read', async (path, label) => {
    const answer = http.get.getMockImplementation()!;
    http.get.mockImplementation(async (url: string) => {
      if (url.endsWith(path)) throw new Error('down');
      return answer(url);
    });
    list();
    const c = within(await card());
    expect(await c.findByText("This couldn't be loaded")).toBeTruthy();
    expect(c.getByText(label)).toBeTruthy();
  });

  it('shows nothing to act on when all is well, and a dash for somebody gone', async () => {
    counts = { total: 0, indexed: 0, indexing: 0, failed: 0, indexingStatus: {} };
    person.name = null;
    list();
    const c = within(await card());
    await c.findByText('0 total, 0 indexed, 0 waiting, 0 failed');
    expect(c.queryByRole('button', { name: 'Action needed' })).toBeNull();
    expect(c.getByText('—')).toBeTruthy();
  });

  it('shows only that it is being removed, not records or an action to take', async () => {
    const answer = http.get.getMockImplementation()!;
    http.get.mockImplementation(async (url: string) =>
      url === '/api/v1/connectors' ? { data: { connectors: [source({ status: 'DELETING' })] } } : answer(url),
    );
    list();
    const c = within(await card());
    expect(c.getByText('Removing')).toBeTruthy();
    expect(c.queryByText('Records')).toBeNull();
    expect(c.queryByRole('button', { name: 'Action needed' })).toBeNull();
  });

  it('opens the source by its chevron, and its records by the count', async () => {
    list();
    const c = within(await card());
    fireEvent.click(c.getByRole('button', { name: 'Manage CRM notes' }));
    expect(nav.push).toHaveBeenLastCalledWith('/workspace/connectors/team/?connectorType=Custom+Source&sourceId=src-1');
    const records = new URL((await c.findByRole('link', { name: /9 total/ })).getAttribute('href')!, 'http://x').searchParams;
    expect(records.get('connectorIds')).toBe('src-1');
    expect(records.get('indexingStatus')).toBeNull();
    expect(records.get('expected')).toBe('9');
  });
});

describe('a custom source page', () => {
  it('has the details, and reads the list again after a rename', async () => {
    http.put.mockResolvedValue({ data: {} });
    detail();
    expect(await screen.findByText('Content is sent by your program')).toBeTruthy();
    expect(await screen.findByText('Ada Admin')).toBeTruthy();
    fireEvent.click(screen.getByText('CRM notes'));
    const field = await screen.findByRole('textbox');
    fireEvent.change(field, { target: { value: 'Tickets' } });
    const before = http.get.mock.calls.filter(([u]) => u === '/api/v1/connectors').length;
    fireEvent.keyDown(field, { key: 'Enter' });
    await waitFor(() => expect(http.put).toHaveBeenCalled());
    await waitFor(() =>
      expect(http.get.mock.calls.filter(([u]) => u === '/api/v1/connectors').length).toBeGreaterThan(before),
    );
  });

  it('can be renamed with the keyboard alone', async () => {
    detail();
    fireEvent.keyDown(await screen.findByRole('button', { name: 'CRM notes' }), { key: 'Enter' });
    expect(await screen.findByRole('textbox')).toBeTruthy();
  });

  it.each([
    ['items', 9, null],
    ['indexed', 5, 'COMPLETED'],
    ['waiting', 2, 'NOT_STARTED,QUEUED,PAUSED,IN_PROGRESS'],
    ['failed', 1, 'FAILED'],
    ['notIndexed', 1, 'EMPTY,FILE_TYPE_NOT_SUPPORTED,PASSWORD_PROTECTED,AUTO_INDEX_OFF,SKIPPED,ENABLE_MULTIMODAL_MODELS'],
  ])('opens All records for the %s figure, which says so when it lists fewer', async (name, value, statuses) => {
    detail();
    const figure = await screen.findByTestId(`custom-source-count-${name}`);
    fireEvent.click(within(figure).getByRole('button'));
    const params = lastPush();
    expect(params.get('view')).toBe('all-records');
    expect(params.get('connectorIds')).toBe('src-1');
    expect(params.get('indexingStatus')).toBe(statuses);
    // What All records makes of the link: every status is kept, and a shorter list is explained.
    const { filter } = parseAllRecordsParams(params);
    expect(listsFewerThanOverview(parseOverviewCount(params), filter, '', { totalItems: 0 })).toBe(true);
    expect(listsFewerThanOverview(parseOverviewCount(params), filter, '', { totalItems: value })).toBe(false);
  });
});
