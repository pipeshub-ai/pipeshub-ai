import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react';
import { useToastStore } from '@/lib/store/toast-store';
import { useUserStore } from '@/lib/store/user-store';
import { createDashboardShareAdapter } from '../share-adapter';
import type { OwnDashboard, SharedDashboard, TileDescription } from '../types';
import { answer, dashboard, failure, result, SECRET, tile } from './fixtures';
import { go, router } from './navigation';
import { renderPage, switchOn } from './setup-page';

vi.mock('next/navigation', async () => (await import('./navigation')).navigation);
vi.mock('@/app/components/pins/api', async () => (await import('./pins')).pinsModule);

const api = vi.hoisted(() => ({ capabilities: vi.fn(), list: vi.fn(), open: vi.fn(), results: vi.fn(), remove: vi.fn(), share: vi.fn(), unshare: vi.fn(), copy: vi.fn() }));
vi.mock('../api', () => ({ DashboardsApi: api }));
const people = vi.hoisted(() => ({ fetchShareUsersPaginated: vi.fn() }));
vi.mock('@/app/components/share/utils', async (original) => ({ ...(await original<object>()), ...people }));

const BOB = { id: 'u-bob', name: 'Bob', email: 'bob@example.com', isInOrg: true };
const since = '2026-12-20T10:00:00.000Z';
const mine = (over = {}) => dashboard([tile({ id: 't1', title: 'Past due' }), tile({ id: 't2', type: 'text', title: 'Note', text: 'Read this first.', query: undefined })], { shareRevision: 4, readers: [], ...over });
const shared = (owner: SharedDashboard['owner']): SharedDashboard => {
  const { id, version, definition, description } = mine();
  return { id, version, definition: { ...definition!, queries: undefined }, description, relation: 'reader', owner };
};

beforeEach(() => {
  switchOn();
  go('dashboardId=d-1');
  useUserStore.setState({ profile: { userId: 'u-ada', fullName: 'Ada', email: 'ada@example.com' } } as never);
  api.capabilities.mockResolvedValue({ available: true, reasons: [] });
  api.results.mockResolvedValue(answer([result('t1')]));
  people.fetchShareUsersPaginated.mockResolvedValue({ users: [BOB], totalCount: 1 });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  useToastStore.setState({ toasts: [] });
});

const openPanel = async () => {
  fireEvent.click(await screen.findByRole('button', { name: /Share$/ }));
  return screen.findByRole('dialog');
};
const choose = async (panel: HTMLElement) => {
  fireEvent.click(await within(panel).findByText('Bob'));
  fireEvent.click(within(panel).getByRole('button', { name: /^Share$/ }));
};
const toasts = () => useToastStore.getState().toasts.map((t) => t.title);

describe('a dashboard that is shared with the person', () => {
  it('says whose it is and that the numbers are their own; nothing on it changes or shares it', async () => {
    api.open.mockResolvedValue(shared({ name: 'Ada', since: null }));
    renderPage();
    expect(await screen.findByText('Shared by Ada · Everybody sees their own numbers')).toBeTruthy();
    expect(screen.queryByRole('button', { name: /Share$/ })).toBeNull();
    await waitFor(() => expect(api.results).toHaveBeenCalled());
    fireEvent.keyDown(screen.getByRole('button', { name: 'Options for this dashboard' }), { key: 'Enter' });
    await screen.findByRole('menu');
    for (const name of ['Save as report', 'Print']) expect(screen.getByRole('menuitem', { name })).toBeTruthy();
    expect(screen.getAllByRole('menuitem')).toHaveLength(2);
  });

  it('says who owns it now after somebody left, and does without a name', async () => {
    api.open.mockResolvedValue(shared({ name: 'Grace', since }));
    renderPage();
    expect(await screen.findByText(/^Now owned by Grace/)).toBeTruthy();
    cleanup();
    api.open.mockResolvedValue(shared({ name: null, since }));
    renderPage();
    expect(await screen.findByText(/^Shared with you/)).toBeTruthy();
  });
});

describe('a copy of a dashboard that is shared with the person', () => {
  const press = async () => fireEvent.click(await screen.findByRole('button', { name: 'Make my own copy' }));
  beforeEach(() => {
    api.open.mockResolvedValue(shared({ name: 'Ada', since: null }));
  });

  it('names the version they read, opens their copy, and says that nobody else sees it', async () => {
    api.copy.mockResolvedValue({ id: 'd-copy', version: 1 });
    renderPage();
    await press();
    await waitFor(() => expect(router.push).toHaveBeenCalledWith('/dashboards/?dashboardId=d-copy'));
    expect(api.copy).toHaveBeenCalledTimes(1);
    expect(api.copy.mock.calls[0]!.slice(0, 2)).toEqual(['d-1', 3]);
    expect(toasts()).toEqual(['Your copy is saved. Only you can see it.']);
  });

  it.each([
    ['the list', ''],
    ['another dashboard', 'dashboardId=d-2'],
  ])('leaves the person where they are when they went to %s meanwhile, and offers the copy there', async (_where, query) => {
    let made = (_: { id: string; version: number }) => {};
    api.copy.mockReturnValue(new Promise((resolve) => (made = resolve)));
    api.list.mockResolvedValue({ items: [], nextCursor: null });
    renderPage();
    await press();
    await waitFor(() => expect(api.copy).toHaveBeenCalledTimes(1));
    act(() => go(query));
    await act(async () => made({ id: 'd-copy', version: 1 }));
    expect(toasts()).toEqual(['Your copy is saved. Only you can see it.']);
    expect(router.push).not.toHaveBeenCalled();
    const { action } = useToastStore.getState().toasts[0]!;
    expect(action?.label).toBe('Open dashboard');
    action!.onClick();
    expect(router.push).toHaveBeenCalledExactlyOnceWith('/dashboards/?dashboardId=d-copy');
  });

  it('sends the same key again after no answer, so that one copy is made, and a new one after a refusal', async () => {
    renderPage();
    for (const error of [failure(undefined), failure(503), failure(422), failure(undefined)]) {
      api.copy.mockRejectedValueOnce(error);
      const before = api.copy.mock.calls.length;
      await press();
      await waitFor(() => expect(api.copy).toHaveBeenCalledTimes(before + 1));
      await waitFor(() => expect(screen.getByRole('button', { name: 'Make my own copy' }).getAttribute('aria-disabled')).toBeNull());
    }
    const [first, second, third, fourth] = api.copy.mock.calls.map((call) => call[2] as string);
    expect(first).toBeTruthy();
    expect([second, third]).toEqual([first, first]);
    expect(fourth).not.toBe(first);
    expect(new Set(toasts())).toEqual(new Set(['The copy could not be made. Try again.']));
  });

  it.each([
    ['version_changed', 'This dashboard has changed since you opened it. Read what it says now, then copy it.', 2],
    ['too_many_dashboards', 'You have as many dashboards as one person can keep. Delete one to save another.', 1],
  ])('%s: says why in its own words', async (reasonCode, text, opened) => {
    api.copy.mockRejectedValue(failure(409, { details: { reasonCode } }));
    renderPage();
    await press();
    await waitFor(() => expect(toasts()).toEqual([text]));
    await waitFor(() => expect(api.open).toHaveBeenCalledTimes(opened));
  });

  it('is not offered on their own', async () => {
    api.open.mockResolvedValue(mine());
    renderPage();
    await screen.findByRole('button', { name: /Share$/ });
    expect(screen.queryByRole('button', { name: 'Make my own copy' })).toBeNull();
  });
});

describe("the person's own dashboard that names something they cannot open", () => {
  const HIDDEN = "This dashboard uses something you can't open.";
  it('says so, shows its tiles and can still be shared', async () => {
    const whole = mine();
    api.open.mockResolvedValue({ ...whole, withheld: 'not_visible', definition: { ...whole.definition!, queries: undefined } });
    renderPage();
    expect(await screen.findByText(HIDDEN)).toBeTruthy();
    expect(within(await openPanel()).getByRole('group', { name: 'What they will read' }).textContent).toContain('Past due');
  });

  it.each([null, 'unknown'])('withheld is %s: claims nothing', async (withheld) => {
    api.open.mockResolvedValue({ ...mine(), withheld });
    renderPage();
    await screen.findByRole('button', { name: /Share$/ });
    expect(screen.queryByText(HIDDEN)).toBeNull();
  });
});

describe('sharing a dashboard', () => {
  it('shows every word they will read, and that everybody sees their own numbers, before it is shared', async () => {
    api.open.mockResolvedValue(mine());
    renderPage();
    const panel = await openPanel();
    const words = within(within(panel).getByRole('group', { name: 'What they will read' }));
    for (const text of [SECRET.dashboardTitle, 'Past due', 'Note', 'Read this first.']) expect(words.getByText(text), text).toBeTruthy();
    expect(words.getByText(SECRET.filterValue), 'the value of a filter').toBeTruthy();
    expect(panel.textContent).toMatch(/counts "assigned to me" counts their tickets, not yours/);
    expect(panel.textContent).toMatch(/They can copy these words/);
    expect(api.share).not.toHaveBeenCalled();
  });

  it('sends the version that was shown and the newest list of readers, and lists who reads it', async () => {
    api.open.mockResolvedValue(mine());
    api.share.mockResolvedValue(mine({ shareRevision: 5, readers: [{ id: BOB.id, name: 'Bob', since }] }));
    api.unshare.mockResolvedValue(mine({ shareRevision: 6, readers: [] }));
    renderPage();
    const panel = await openPanel();
    await choose(panel);
    await waitFor(() => expect(api.share).toHaveBeenCalledWith('d-1', { version: 3, shareRevision: 4, people: [BOB.id] }));
    expect(await screen.findByText('People who can read it: 1 · Everybody sees their own numbers')).toBeTruthy();
    expect(api.open, 'the page is not opened anew').toHaveBeenCalledTimes(1);
  });

  it('adds nobody while what the tiles count could not be read; whoever reads it can still be taken off', async () => {
    api.open.mockResolvedValue({ ...mine({ readers: [{ id: 'u-eve', name: 'Eve', since }] }), withheld: 'unknown', description: null, descriptionReason: 'unavailable' });
    renderPage();
    const panel = await openPanel();
    expect(await within(panel).findByText('Eve')).toBeTruthy();
    await choose(panel);
    await waitFor(() => expect(toasts()).toEqual(['What your tiles count could not be read just now, so nobody was added. Try again in a minute.']));
    expect(api.share).not.toHaveBeenCalled();
  });

  /** With other words of the server for one of its tiles, or none of them. */
  const saying = (id: string, over: Partial<TileDescription> | null): OwnDashboard => {
    const one = mine({ readers: [{ id: 'u-eve', name: 'Eve', since }] });
    const tiles = one.description!.tiles.flatMap((said) => (said.tile !== id ? [said] : over ? [{ ...said, ...over }] : []));
    return { ...one, description: { ...one.description!, tiles } };
  };
  const UNSAID = saying('t1', { status: 'unsupported', reason: 'switched_off', sentence: undefined });

  it('gives nobody a tile that does not say what it counts, and says why', async () => {
    api.open.mockResolvedValue(UNSAID);
    renderPage();
    await choose(await openPanel());
    await waitFor(() => expect(toasts()).toEqual(['Nobody was added. Every tile has to say what it counts before this can be shared.']));
    expect(api.share).not.toHaveBeenCalled();
  });

  it.each([
    ['a text counts nothing, so nothing has to be said of it', saying('t2', null)],
    ['a tile to repair says what it was to count', saying('t1', { status: 'unsupported', reason: 'needs_repair' })],
  ])('is not held up where %s', async (_why, shown) => {
    api.open.mockResolvedValue(shown);
    api.share.mockResolvedValue(shown);
    renderPage();
    await choose(await openPanel());
    await waitFor(() => expect(api.share).toHaveBeenCalledWith('d-1', { version: 3, shareRevision: 4, people: [BOB.id] }));
    expect(toasts().join()).not.toMatch(/Nobody was added|nobody was added/);
  });

  it.each([
    ['one tile does not say what it counts', UNSAID],
    ['nothing could be described', { ...UNSAID, description: null, descriptionReason: 'unavailable' as const }],
    ['the definition is of a newer version', { ...UNSAID, definition: null }],
  ])('takes somebody off also when %s', async (_when, shown) => {
    api.unshare.mockResolvedValue({ ...shown, shareRevision: 5, readers: [] });
    const adapter = createDashboardShareAdapter(shown, ((key: string) => key) as never, { onChanged: vi.fn(), onOutdated: vi.fn() });
    await expect(adapter.share({ userIds: [BOB.id], teamIds: [], role: 'READER' })).rejects.toThrow();
    expect(api.share).not.toHaveBeenCalled();
    await adapter.removeMember('u-eve', 'user');
    expect(api.unshare).toHaveBeenCalledExactlyOnceWith('d-1', { version: 3, shareRevision: 4, people: ['u-eve'] });
    expect((await adapter.getSharedMembers()).map((one) => one.id)).not.toContain('u-eve');
  });

  it.each([
    ['version_changed', 'This dashboard has changed since you opened it. Read what it says now, then share it.', 2],
    ['not_members', 'One of these people is no longer a member. Choose them again.', 1],
    ['too_many_readers', 'A dashboard can be shared with 100 people at most.', 1],
  ])('%s: says why in its own words', async (reasonCode, text, opened) => {
    api.open.mockResolvedValue(mine());
    api.share.mockRejectedValue(failure(409, { details: { reasonCode } }));
    renderPage();
    await choose(await openPanel());
    await waitFor(() => expect(toasts()).toEqual([text]));
    await waitFor(() => expect(api.open).toHaveBeenCalledTimes(opened));
  });

  it('tells the owner who stopped it', async () => {
    api.open.mockResolvedValue(mine({ sharingStopped: { by: 'Grace', at: new Date().toISOString() } }));
    renderPage();
    expect(await screen.findByText(/^Grace stopped the sharing .* Only you can open this now\.$/)).toBeTruthy();
    cleanup();
    api.open.mockResolvedValue(mine({ sharingStopped: { by: null, at: new Date().toISOString() } }));
    renderPage();
    expect(await screen.findByText(/^An administrator stopped the sharing/)).toBeTruthy();
  });
});

describe('the list', () => {
  it('tells the own ones from those of others, which cannot be deleted', async () => {
    go('');
    const savedAt = new Date().toISOString();
    api.list.mockResolvedValue({
      items: [
        { id: 'a', title: 'Mine', savedAt, relation: 'owner', readers: 2 },
        { id: 'b', title: 'Private', savedAt, relation: 'owner', readers: 0 },
        { id: 'c', title: 'Of Grace', savedAt, relation: 'reader', owner: { name: 'Grace' } },
      ],
      pagination: { page: 1, limit: 25, totalCount: 3, totalPages: 1 },
    });
    renderPage();
    const row = async (name: string) => within((await screen.findByRole('link', { name })).closest('tr')!);
    expect((await row('Mine')).getByText('People who can read it: 2')).toBeTruthy();
    expect((await row('Private')).queryByText(/People who can read it/)).toBeNull();
    expect((await row('Of Grace')).getByText('Shared by Grace')).toBeTruthy();
    expect((await row('Of Grace')).queryByRole('button')).toBeNull();
    expect((await row('Mine')).getByRole('button')).toBeTruthy();
  });
});
