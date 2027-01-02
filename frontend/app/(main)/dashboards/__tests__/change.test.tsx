import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, renderHook, screen, waitFor, within } from '@testing-library/react';
import { clearSessionCache } from '@/lib/api/session-cache';
import { useToastStore } from '@/lib/store/toast-store';
import { canChange, canRemove, changed, moveTile } from '../edit';
import type { Tiles } from '../refresh';
import type { OwnDashboard, ResultsRequest } from '../types';
import { usePrint } from '../use-printing';
import { SECRET, answer, dashboard, deferred, definition, failure, result, tile } from './fixtures';
import { go } from './navigation';
import { renderPage, switchOn } from './setup-page';

vi.mock('next/navigation', async () => (await import('./navigation')).navigation);
vi.mock('@/app/components/pins/api', async () => (await import('./pins')).pinsModule);

const api = vi.hoisted(() => ({
  capabilities: vi.fn(), list: vi.fn(), open: vi.fn(), results: vi.fn(), remove: vi.fn(), save: vi.fn(), versions: vi.fn(), restore: vi.fn(), takeOutUnseen: vi.fn(),
  share: vi.fn(), unshare: vi.fn(), copy: vi.fn(),
}));
vi.mock('../api', () => ({ DashboardsApi: api }));
const people = vi.hoisted(() => ({ fetchShareUsersPaginated: vi.fn() }));
vi.mock('@/app/components/share/utils', async (original) => ({ ...(await original<object>()), ...people }));

const TILES = [
  tile({ id: 't1', title: SECRET.tileTitle }),
  tile({ id: 't2', title: 'By a person', query: 'keyed', width: 'half' }),
  tile({ id: 't3', title: 'About', type: 'text', query: undefined, width: 'full', text: 'Words' }),
];
/** Every query is used by a tile, as the server demands of whatever it keeps. */
const kept = (over: Partial<OwnDashboard> = {}, tiles = TILES): OwnDashboard => {
  const { plain, keyed } = definition([]).queries!;
  const d = dashboard(tiles);
  return { ...d, definition: { ...d.definition!, queries: { plain, keyed } }, ...over };
};
const conflict = (reasonCode: string) => failure(409, { reasonCode });
/** The server's refusal of what other people would read. */
const readersSee = (changes: object[]) => failure(409, { reasonCode: 'readers_see_changes', details: { readers: 2, shareRevision: 4, changes } });

beforeEach(() => {
  switchOn();
  go('dashboardId=d-1');
  api.capabilities.mockResolvedValue({ available: true, reasons: [] });
  api.open.mockResolvedValue(kept());
  api.results.mockImplementation(async (_id: string, request: ResultsRequest) => answer(request.tiles.map((id) => result(id, { value: 4321 }))));
  api.save.mockResolvedValue(undefined);
  api.restore.mockResolvedValue(undefined);
  api.versions.mockResolvedValue({
    items: [
      { version: 3, title: SECRET.dashboardTitle, savedAt: '2026-06-03T10:00:00Z' },
      { version: 2, title: 'Before', savedAt: '2026-06-02T10:00:00Z' },
      { version: 1, title: 'At first', savedAt: '2026-06-01T10:00:00Z' },
    ],
  });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  Object.values(api).forEach((mock) => mock.mockReset());
  useToastStore.setState({ toasts: [] });
});

const button = (name: string | RegExp) => screen.getByRole('button', { name });
/** As a person does: what is pressed has the focus. */
const press = (name: string | RegExp) => act(async () => {
  button(name).focus();
  fireEvent.click(button(name));
});
/** As in a browser where a click gives a button no focus. */
const pressWithoutFocus = (name: string | RegExp) => act(async () => {
  (document.activeElement as HTMLElement | null)?.blur();
  fireEvent.click(button(name));
});
const type = (field: HTMLElement, value: string) => fireEvent.change(field, { target: { value } });
const toasts = () => useToastStore.getState().toasts.map((one) => one.title);
/** The page's own status; the dragging library adds an empty one. */
const said = () => screen.getAllByRole('status')[0].textContent;
const nameField = () => screen.getByRole('textbox', { name: 'Title' });

async function openMenu() {
  renderPage();
  await screen.findAllByText('4,321');
  fireEvent.keyDown(button('Options for this dashboard'), { key: 'Enter' });
  await screen.findByRole('menu');
}
async function choose(item: string) {
  await openMenu();
  await act(async () => { fireEvent.click(screen.getByRole('menuitem', { name: item })); });
}
const edit = async () => {
  await choose('Edit');
  await screen.findByRole('heading', { name: 'Edit dashboard' });
};
/** The tiles in the order on the page. */
const order = () => within(screen.getByRole('list', { name: 'Tiles' })).getAllByRole('textbox').map((field) => (field as HTMLInputElement).value);
const sent = () => api.save.mock.calls[0][1] as { version: number; shareRevision: number; definition: { title: string; queries: object; tiles: { id: string; title: string; width: string }[] } };

describe('what a change is', () => {
  it('a tile moves to its place, and no further than the ends', () => {
    const ids = (tiles: typeof TILES) => tiles.map((one) => one.id).join();
    expect(ids(moveTile(TILES, 't1', 2))).toBe('t2,t3,t1');
    expect(ids(moveTile(TILES, 't3', 0))).toBe('t3,t1,t2');
    expect(ids(moveTile(TILES, 't2', -4))).toBe('t2,t1,t3');
    expect(ids(moveTile(TILES, 't2', 9))).toBe('t1,t3,t2');
    expect(ids(moveTile(TILES, 'no such', 0))).toBe('t1,t2,t3');
    expect(ids(TILES)).toBe('t1,t2,t3');
  });

  it('keeps every part it does not change, and drops only the queries that nobody uses any more', () => {
    const before = { ...definition(TILES), layout: 'grid', weekStartsOn: 'sunday' };
    const after = changed(before, '  New  ', [TILES[1]]);
    expect(after).toEqual({ ...before, title: 'New', tiles: [TILES[1]], queries: { keyed: before.queries.keyed } });
  });

  it('the last tile that shows records stays', () => {
    expect(TILES.map((one) => canRemove(TILES, one.id))).toEqual([true, true, true]);
    expect([TILES[0], TILES[2]].map((one) => canRemove([TILES[0], TILES[2]], one.id))).toEqual([false, true]);
  });

  it('a dashboard that is not here as a whole is not changed: a tile of a newer version, no queries, no words', () => {
    expect(canChange(kept())).toBe(true);
    expect(canChange(kept({}, [...TILES, { id: 't4' }]))).toBe(false);
    expect(canChange(kept({ withheld: 'not_visible', definition: { ...kept().definition!, queries: undefined } }))).toBe(false);
    expect(canChange(kept({ description: null }))).toBe(false);
  });
});

describe('changing a dashboard on its page', () => {
  it('saves name, order, width and removal at once, from the version that was seen, and opens the new one', async () => {
    await edit();
    expect(button('Save')).toHaveProperty('disabled', true);
    type(nameField(), 'Second name');
    type(screen.getAllByRole('textbox', { name: 'Title of the tile' })[0], 'Late ones');
    await press('Move "Late ones" later');
    expect(order()).toEqual(['By a person', 'Late ones', 'About']);
    await press('Remove "By a person"');
    expect(order()).toEqual(['Late ones', 'About']);
    expect(screen.queryByRole('button', { name: 'Remove "Late ones"' })).toBeNull();
    api.open.mockResolvedValue(kept({ version: 4 }));
    await press('Save');
    expect(sent()).toMatchObject({ version: 3, shareRevision: 0, definition: { title: 'Second name', tiles: [{ id: 't1', title: 'Late ones' }, { id: 't3' }] } });
    expect(Object.keys(sent().definition.queries)).toEqual(['plain']);
    await screen.findAllByText('4,321');
    expect(screen.queryByRole('heading', { name: 'Edit dashboard' })).toBeNull();
    expect(api.open).toHaveBeenCalledTimes(2);
    expect(api.results.mock.calls.at(-1)![1]).toMatchObject({ version: 4 });
    expect(toasts()).toEqual(['Dashboard saved']);
  });

  it('keeps the focus on the arrow, also at the end of the way, and says where the tile is', async () => {
    await edit();
    const arrow = button('Move "By a person" later');
    arrow.focus();
    await press('Move "By a person" later');
    expect(document.activeElement).toBe(button('Move "By a person" later'));
    expect(button('Move "By a person" later').getAttribute('aria-disabled')).toBe('true');
    expect(said()).toBe('"By a person", place 3 of 3');
    await press('Move "By a person" later');
    expect(order()).toEqual([SECRET.tileTitle, 'About', 'By a person']);
    await press('Remove "By a person"');
    expect(document.activeElement?.getAttribute('aria-label')).toBe('"About", place 2 of 2');
    expect(said()).toBe('"By a person" removed.');
  });

  it('saves nothing without a title', async () => {
    await edit();
    type(nameField(), '   ');
    expect(screen.getByText('A title is needed.')).toBeTruthy();
    expect(nameField().getAttribute('aria-invalid')).toBe('true');
    expect(button('Save')).toHaveProperty('disabled', true);
    type(nameField(), 'Named');
    expect(button('Save')).toHaveProperty('disabled', false);
    type(screen.getAllByRole('textbox', { name: 'Title of the tile' })[1], '');
    expect(button('Save')).toHaveProperty('disabled', true);
  });

  it('saves no tile that does not say what it counts, says why, and saves the rest once that tile is removed', async () => {
    const why = 'This can be saved once every tile says what it counts.';
    const without = kept();
    without.description!.tiles[1] = { tile: 't2', status: 'unsupported', reason: 'collection_and_folder' };
    api.open.mockResolvedValue(without);
    await edit();
    expect(screen.getByText(why)).toBeTruthy();
    type(nameField(), 'Named');
    expect(button('Save')).toHaveProperty('disabled', true);
    await press('Remove "By a person"');
    expect(screen.queryByText(why)).toBeNull();
    await press('Save');
    expect(sent().definition.tiles.map((one) => one.id)).toEqual(['t1', 't3']);
  });

  it('saves a tile to repair, which the server describes though it counts nothing', async () => {
    const broken = kept();
    Object.assign(broken.description!.tiles[1], { status: 'unsupported', reason: 'needs_repair' });
    api.open.mockResolvedValue(broken);
    await edit();
    type(nameField(), 'Named');
    expect(button('Save')).toHaveProperty('disabled', false);
  });

  it('leaves without a question when nothing was changed, and asks before it throws a change away', async () => {
    await edit();
    await press('Cancel');
    expect(screen.getAllByText('4,321').length).toBeGreaterThan(0);
    cleanup();
    await edit();
    type(nameField(), 'Another');
    const leaving = new Event('beforeunload', { cancelable: true });
    window.dispatchEvent(leaving);
    expect(leaving.defaultPrevented).toBe(true);
    await press('Cancel');
    await press('Keep editing');
    await waitFor(() => expect(document.activeElement).toBe(button('Cancel')));
    expect(nameField()).toHaveProperty('value', 'Another');
    await press('Cancel');
    await press('Discard');
    expect(screen.getByRole('heading', { name: SECRET.dashboardTitle })).toBeTruthy();
    expect(api.save).not.toHaveBeenCalled();
    const gone = new Event('beforeunload', { cancelable: true });
    window.dispatchEvent(gone);
    expect(gone.defaultPrevented).toBe(false);
  });

  it('a save that lost says so, keeps what was typed, and offers the new version', async () => {
    api.save.mockRejectedValue(conflict('version_changed'));
    await edit();
    type(nameField(), 'Mine');
    await press('Save');
    expect((await screen.findByRole('alert')).textContent).toContain('This dashboard was saved again after you opened it');
    expect(nameField()).toHaveProperty('value', 'Mine');
    expect(button('Save')).toHaveProperty('disabled', true);
    api.open.mockResolvedValue(kept({ version: 5 }));
    await press('Load it');
    await press('Keep editing');
    await waitFor(() => expect(document.activeElement).toBe(button('Load it')));
    expect(nameField()).toHaveProperty('value', 'Mine');
    expect(api.open).toHaveBeenCalledTimes(1);
    await press('Load it');
    await press('Discard');
    await screen.findAllByText('4,321');
    expect(api.results.mock.calls.at(-1)![1]).toMatchObject({ version: 5 });
  });

  it('a refusal for another reason is not taken for a newer version', async () => {
    api.save.mockRejectedValue(conflict('newer_version'));
    await edit();
    type(nameField(), 'Mine');
    await press('Save');
    expect((await screen.findByRole('alert')).textContent).toContain('Your changes could not be saved. Try again.');
    expect(button('Save')).toHaveProperty('disabled', false);
  });

  /** Opens the editor while a refresh is on its way; what comes back refuses that refresh. */
  const editDuringRefresh = async () => {
    const answers: { reject: (e: unknown) => void }[] = [];
    api.results.mockImplementationOnce(async (_id: string, request: ResultsRequest) => answer(request.tiles.map((id) => result(id, { value: 4321 }))));
    api.results.mockImplementation(() => {
      const late = deferred<never>();
      answers.push(late);
      return late.promise;
    });
    renderPage();
    await screen.findAllByText('4,321');
    await press('Refresh');
    fireEvent.keyDown(button('Options for this dashboard'), { key: 'Enter' });
    await act(async () => { fireEvent.click(await screen.findByRole('menuitem', { name: 'Edit' })); });
    type(nameField(), 'Half done');
    return (error: unknown) => act(async () => { answers.forEach((late) => late.reject(error)); });
  };

  it('says it as soon as the page learns of another version, and takes nothing away', async () => {
    const refuse = await editDuringRefresh();
    api.open.mockResolvedValue(kept({ version: 4 }));
    await refuse(conflict('version_changed'));
    expect((await screen.findByRole('alert')).textContent).toContain('This dashboard was saved again after you opened it');
    expect(nameField()).toHaveProperty('value', 'Half done');
  });

  it('claims no newer version when the dashboard only could not be read again: the save decides', async () => {
    const refuse = await editDuringRefresh();
    api.open.mockRejectedValue(failure(503));
    await refuse(conflict('version_changed'));
    expect(api.open).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole('alert')).toBeNull();
    expect(nameField()).toHaveProperty('value', 'Half done');
    api.save.mockRejectedValue(conflict('version_changed'));
    await press('Save');
    expect(sent()).toMatchObject({ version: 3, definition: { title: 'Half done' } });
    expect((await screen.findByRole('alert')).textContent).toContain('This dashboard was saved again after you opened it');
  });

  it('leaves nothing of what was typed when the access ends meanwhile', async () => {
    const refuse = await editDuringRefresh();
    await refuse(failure(404));
    await screen.findByText("You can't open this any more.");
    expect(screen.queryByRole('textbox')).toBeNull();
    for (const word of ['Half done', SECRET.tileTitle]) expect(document.documentElement.outerHTML).not.toContain(word);
  });

  it('another failure says so and can be tried again; an ended access closes the page', async () => {
    api.save.mockRejectedValueOnce(failure(500));
    await edit();
    type(nameField(), 'Mine');
    await press('Save');
    expect((await screen.findByRole('alert')).textContent).toContain('Your changes could not be saved. Try again.');
    api.save.mockRejectedValueOnce(failure(404));
    api.open.mockRejectedValue(failure(404));
    await press('Save');
    await screen.findByText("You can't open this any more.");
    expect(document.documentElement.outerHTML).not.toContain('Mine');
  });

  it('is sent once, however often it is pressed', async () => {
    const answered = deferred<void>();
    api.save.mockReturnValue(answered.promise);
    await edit();
    type(nameField(), 'Mine');
    fireEvent.click(button('Save'));
    fireEvent.click(button(/Save/));
    expect(api.save).toHaveBeenCalledTimes(1);
    await act(async () => answered.resolve());
  });

  it('cannot be changed while it is saved, and can again when that failed', async () => {
    const answered = deferred<void>();
    api.save.mockReturnValue(answered.promise);
    await edit();
    type(nameField(), 'Mine');
    const fields = () => [...screen.getAllByRole('textbox'), ...screen.getAllByRole('combobox'), ...screen.getAllByRole('button', { name: /^(Move|Remove) / }), screen.getByTestId('drag-t1')];
    const held = () => fields().filter((one) => one.closest('[inert]')).length;
    expect(held()).toBe(0);
    await press('Save');
    expect(held()).toBe(fields().length);
    await act(async () => answered.reject(failure(500)));
    expect(held()).toBe(0);
    expect(nameField()).toHaveProperty('value', 'Mine');
  });

  it('needs no licence: where sharing is not covered its owner changes it, sees its versions, prints and deletes it', async () => {
    api.open.mockResolvedValue(kept({ sharingAvailable: false, readers: [{ id: 'u-bob', name: 'Bob', since: '2026-06-01T10:00:00Z' }] }));
    await openMenu();
    expect(screen.getAllByRole('menuitem').map((one) => one.textContent!.replace(/^[a-z_]+(?=[A-Z])/, ''))).toEqual(['Edit', 'Version history', 'Pin', 'Print', 'Delete']);
    await act(async () => { fireEvent.click(screen.getByRole('menuitem', { name: 'Edit' })); });
    type(nameField(), 'Mine');
    await press('Save');
    expect(sent()).toMatchObject({ version: 3, definition: { title: 'Mine' } });
    expect(toasts()).toEqual(['Dashboard saved']);
    cleanup();
    await choose('Version history');
    await screen.findAllByRole('listitem');
    await press('Restore version 2');
    expect(api.restore).toHaveBeenCalledTimes(1);
  });

  it('leaves nothing on the screen when the session ends', async () => {
    await edit();
    type(nameField(), 'Mine alone');
    api.open.mockReturnValue(new Promise(() => {}));
    await act(async () => { clearSessionCache(); });
    for (const word of ['Mine alone', SECRET.tileTitle, SECRET.filterValue]) expect(document.documentElement.outerHTML).not.toContain(word);
  });

  it('is not offered where a save would lose something or nobody can see what the tiles count', async () => {
    const newer = kept({}, [...TILES, { id: 't4' }]);
    newer.description!.tiles[3] = { tile: 't4', status: 'unsupported', reason: 'newer_version' };
    api.open.mockResolvedValue(newer);
    await openMenu();
    expect(screen.queryByRole('menuitem', { name: 'Edit' })).toBeNull();
    expect(screen.getByRole('menuitem', { name: 'Version history' })).toBeTruthy();
    cleanup();
    api.open.mockResolvedValue(kept({ description: null, descriptionReason: 'unavailable' }));
    renderPage();
    await screen.findByRole('heading', { name: SECRET.dashboardTitle });
    fireEvent.keyDown(button('Options for this dashboard'), { key: 'Enter' });
    await screen.findByRole('menu');
    expect(screen.queryByRole('menuitem', { name: 'Edit' })).toBeNull();
  });

  it('keeps the interval the person had chosen', async () => {
    api.open.mockResolvedValue(kept({ definition: { ...kept().definition!, refreshSeconds: null } }));
    renderPage();
    await screen.findAllByText('4,321');
    const select = () => screen.getByRole('combobox', { name: 'Automatic refresh' });
    fireEvent.keyDown(select(), { key: 'Enter' });
    await act(async () => { fireEvent.keyDown(await screen.findByRole('option', { name: 'Every 15 min' }), { key: 'Enter' }); });
    expect(select().textContent).toBe('Every 15 min');
    fireEvent.keyDown(button('Options for this dashboard'), { key: 'Enter' });
    await act(async () => { fireEvent.click(await screen.findByRole('menuitem', { name: 'Edit' })); });
    await press('Cancel');
    expect(select().textContent).toBe('Every 15 min');
  });
});

describe('changing a dashboard that others read', () => {
  const shared = (over: Partial<OwnDashboard> = {}) => kept({ shareRevision: 4, readers: [{ id: 'u-bob', name: 'Bob', since: '2026-06-01T10:00:00Z' }], ...over });
  const words = [
    { tile: null, parts: ['title'], title: 'For everybody' },
    { tile: 't2', parts: ['removed'] },
    { tile: 't1', parts: ['title'], title: 'Late', sentence: [{ text: 'The number of records', kind: 'plain' }] },
    { tile: 't3', parts: ['text'], title: 'About', text: 'New words' },
  ];
  /** As the server sends it while nobody can say what the tile counts, for whatever reason. */
  const notSaid = { tile: 't9', parts: ['added'], title: 'New here' };
  const WHY_NOT = 'This can be saved once every tile says what it counts.';
  beforeEach(() => {
    api.open.mockResolvedValue(shared());
  });

  it('is saved only after a yes to every word that is new to them, for the readers who were named', async () => {
    api.save.mockRejectedValueOnce(readersSee(words));
    await edit();
    type(nameField(), 'For everybody');
    await press('Save');
    const dialog = await screen.findByRole('alertdialog', { name: 'Show this to the people who read it?' });
    expect(dialog.textContent).toContain('People who can read it: 2');
    expect(dialog.textContent).not.toContain(WHY_NOT);
    expect(within(dialog).getAllByRole('listitem').map((row) => row.textContent)).toEqual([
      'For everybody', 'By a personThis tile goes away.', 'LateThe number of records', 'AboutNew words',
    ]);
    expect(screen.queryByRole('alert')).toBeNull();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    expect(screen.queryByRole('alertdialog')).toBeNull();
    expect(nameField()).toHaveProperty('value', 'For everybody');
    await waitFor(() => expect(document.activeElement).toBe(button('Save')));
    expect(api.save).toHaveBeenCalledTimes(1);
    expect(sent()).not.toMatchObject({ confirmAudience: expect.anything() });

    api.save.mockRejectedValueOnce(readersSee(words));
    await press('Save');
    await act(async () => { fireEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Save' })); });
    expect(api.save.mock.calls[2]![1]).toMatchObject({ version: 3, shareRevision: 4, confirmAudience: 4, definition: { title: 'For everybody' } });
    expect(toasts()).toEqual(['Dashboard saved']);
  });

  it('takes no yes to a tile that does not say what it counts, and says why', async () => {
    api.save.mockRejectedValueOnce(readersSee([...words, notSaid]));
    await edit();
    type(nameField(), 'For everybody');
    await press('Save');
    const dialog = await screen.findByRole('alertdialog');
    expect(within(dialog).getAllByRole('listitem').at(-1)!.textContent).toBe('New hereThis tile does not say what it counts.');
    expect(dialog.textContent).toContain(WHY_NOT);
    expect(within(dialog).getAllByRole('button').map((one) => one.textContent)).toEqual(['Close']);
    fireEvent.click(within(dialog).getByRole('button', { name: 'Close' }));
    expect(screen.queryByRole('alertdialog')).toBeNull();
    expect(nameField()).toHaveProperty('value', 'For everybody');
    await waitFor(() => expect(document.activeElement).toBe(button('Save')));
    expect(api.save).toHaveBeenCalledTimes(1);
  });

  it('a tile that does not say what it counts can be taken out, with a yes to that', async () => {
    api.save
      .mockRejectedValueOnce(readersSee([{ tile: 't2', parts: ['title'], title: 'By a person' }]))
      .mockRejectedValueOnce(readersSee([{ tile: 't2', parts: ['removed'] }]));
    await edit();
    type(nameField(), 'For everybody');
    await press('Save');
    fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Close' }));
    await press('Remove "By a person"');
    await press('Save');
    const dialog = await screen.findByRole('alertdialog');
    expect(dialog.textContent).not.toContain(WHY_NOT);
    await act(async () => { fireEvent.click(within(dialog).getByRole('button', { name: 'Save' })); });
    expect(api.save.mock.calls[2]![1]).toMatchObject({ confirmAudience: 4 });
    expect(api.save.mock.calls[2]![1].definition.tiles.map((one: { id: string }) => one.id)).toEqual(['t1', 't3']);
    expect(toasts()).toEqual(['Dashboard saved']);
  });

  it.each(['Restore version 2', 'Take it out'])('"%s" takes no such yes either', async (asking) => {
    const call = asking === 'Take it out' ? api.takeOutUnseen : api.restore;
    call.mockRejectedValue(readersSee([words[0]!, { ...notSaid, sentence: [] }]));
    if (call === api.takeOutUnseen) {
      api.open.mockResolvedValue(shared({ withheld: 'not_visible', definition: { ...kept().definition!, queries: undefined } }));
      renderPage();
      await screen.findAllByText('4,321');
    } else {
      await choose('Version history');
      await screen.findAllByRole('listitem');
    }
    await press(asking);
    const dialog = await screen.findByRole('alertdialog');
    expect(dialog.textContent).toContain(WHY_NOT);
    expect(within(dialog).queryByRole('button', { name: 'Save' })).toBeNull();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Close' }));
    await waitFor(() => expect(document.activeElement).toBe(button(asking)));
    expect(call).toHaveBeenCalledTimes(1);
  });

  it('a yes that comes too late is no yes: the page says that it was saved again', async () => {
    api.save.mockRejectedValueOnce(readersSee(words)).mockRejectedValueOnce(conflict('version_changed'));
    await edit();
    type(nameField(), 'For everybody');
    await press('Save');
    await act(async () => { fireEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Save' })); });
    expect(screen.queryByRole('alertdialog')).toBeNull();
    expect((await screen.findByRole('alert')).textContent).toContain('This dashboard was saved again after you opened it');
  });

  it('gives the keyboard back to the button that asked, also where the click gave it none', async () => {
    const asks = readersSee(words.slice(0, 1));
    const cancelled = async (asking: string) => {
      await pressWithoutFocus(asking);
      fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Cancel' }));
      await waitFor(() => expect(document.activeElement).toBe(button(asking)));
    };
    api.save.mockRejectedValue(asks);
    await edit();
    type(nameField(), 'For everybody');
    await cancelled('Save');
    cleanup();
    api.restore.mockRejectedValue(asks);
    await choose('Version history');
    await screen.findAllByRole('listitem');
    await cancelled('Restore version 2');
    cleanup();
    api.takeOutUnseen.mockRejectedValue(asks);
    api.open.mockResolvedValue(shared({ withheld: 'not_visible', definition: { ...kept().definition!, queries: undefined } }));
    renderPage();
    await screen.findAllByText('4,321');
    await cancelled('Take it out');
  });

  it('a version comes back only after the same question', async () => {
    api.restore.mockRejectedValueOnce(readersSee(words.slice(0, 1))).mockRejectedValueOnce(readersSee(words.slice(0, 1)));
    await choose('Version history');
    await screen.findAllByRole('listitem');
    await press('Restore version 2');
    fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(document.activeElement).toBe(button('Restore version 2')));
    await press('Restore version 2');
    const dialog = await screen.findByRole('alertdialog');
    expect(dialog.textContent).toContain('For everybody');
    await act(async () => { fireEvent.click(within(dialog).getByRole('button', { name: 'Save' })); });
    expect(api.restore.mock.calls.slice(1).map((call) => call[1])).toEqual([
      { version: 3, shareRevision: 4, restore: 2, confirmAudience: undefined },
      { version: 3, shareRevision: 4, restore: 2, confirmAudience: 4 },
    ]);
    expect(toasts()).toEqual(['Version 2 is back']);
  });

  it.each([
    [{ timezone: 'Europe/Berlin', weekStartsOn: 'sunday' }, 'Days are counted in the time zone Europe/Berlin.First day of the week: Sunday'],
    [{ timezone: 'viewer', weekStartsOn: 'monday' }, 'Days are counted in the time zone of whoever is looking.First day of the week: Monday'],
    [{ weekStartsOn: 'saturday' }, 'First day of the week: Saturday'],
  ])('a version with other settings comes back after a yes to what they will be: %o', async (settings, said) => {
    api.restore.mockRejectedValue(readersSee([{ tile: null, parts: Object.keys(settings), ...settings }]));
    await choose('Version history');
    await screen.findAllByRole('listitem');
    await press('Restore version 2');
    const dialog = await screen.findByRole('alertdialog');
    expect(within(dialog).getByRole('listitem').textContent).toBe(SECRET.dashboardTitle + said);
    expect(within(dialog).getByRole('button', { name: 'Save' })).toBeTruthy();
  });

  it('goes on from the readers of now when they were changed on this page, also after leaving the editor', async () => {
    people.fetchShareUsersPaginated.mockResolvedValue({ users: [{ id: 'u-eve', name: 'Eve', email: 'eve@example.com', isInOrg: true }], totalCount: 1 });
    const since = '2026-06-02T10:00:00Z';
    // As the server answers: with the dashboard, but without what it counts, which it was not asked about.
    const { description: _, ...told } = shared({ shareRevision: 5, withheld: 'unknown', definition: { ...kept().definition!, queries: undefined } });
    api.share.mockResolvedValue({ ...told, readers: ['Bob', 'Eve'].map((name) => ({ id: name, name, since })) });
    renderPage();
    await screen.findAllByText('4,321');
    await press(/Share$/);
    const panel = await screen.findByRole('dialog');
    fireEvent.click(await within(panel).findByText('Eve'));
    await act(async () => { fireEvent.click(within(panel).getByRole('button', { name: /^Share$/ })); });
    expect(api.share).toHaveBeenCalledWith('d-1', { version: 3, shareRevision: 4, people: ['u-eve'] });
    fireEvent.keyDown(panel, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    const openEditor = async () => {
      fireEvent.keyDown(button('Options for this dashboard'), { key: 'Enter' });
      await act(async () => { fireEvent.click(await screen.findByRole('menuitem', { name: 'Edit' })); });
    };
    await openEditor();
    expect(screen.queryByRole('alert')).toBeNull();
    await press('Cancel');
    expect(screen.getByText(/^People who can read it: 2/)).toBeTruthy();
    await openEditor();
    type(nameField(), 'Mine again');
    await press('Save');
    expect(sent()).toMatchObject({ version: 3, shareRevision: 5, definition: { queries: kept().definition!.queries } });
  });
});

describe('a dashboard that names something its owner cannot open', () => {
  const cut = () => kept({ shareRevision: 4, withheld: 'not_visible', definition: { ...kept().definition!, queries: undefined } });
  beforeEach(() => {
    api.open.mockResolvedValue(cut());
  });

  it('is not edited until that is taken out, which asks before readers see it', async () => {
    const asks = readersSee([{ tile: 't1', parts: ['query'], title: 'Late', sentence: [{ text: 'Nothing', kind: 'plain' }] }]);
    api.takeOutUnseen.mockRejectedValueOnce(asks).mockRejectedValueOnce(asks);
    await openMenu();
    expect(screen.queryByRole('menuitem', { name: 'Edit' })).toBeNull();
    fireEvent.keyDown(screen.getByRole('menu'), { key: 'Escape' });
    await press('Take it out');
    fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Cancel' }));
    await waitFor(() => expect(document.activeElement).toBe(button('Take it out')));
    await press('Take it out');
    api.open.mockResolvedValue(kept({ version: 4, shareRevision: 4 }));
    await act(async () => { fireEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Save' })); });
    expect(api.takeOutUnseen.mock.calls.slice(1)).toEqual([
      ['d-1', { version: 3, shareRevision: 4, confirmAudience: undefined }],
      ['d-1', { version: 3, shareRevision: 4, confirmAudience: 4 }],
    ]);
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Take it out' })).toBeNull());
    fireEvent.keyDown(button('Options for this dashboard'), { key: 'Enter' });
    expect(await screen.findByRole('menuitem', { name: 'Edit' })).toBeTruthy();
  });

  it.each([[failure(503), 1], [conflict('version_changed'), 2], [failure(404), 2]])('says when it could not be, and reads it again only when it has changed', async (error, opened) => {
    api.takeOutUnseen.mockRejectedValue(error);
    renderPage();
    await screen.findAllByText('4,321');
    await press('Take it out');
    expect(toasts()).toEqual(['It could not be taken out. Try again.']);
    await waitFor(() => expect(api.open).toHaveBeenCalledTimes(opened));
  });
});

describe('the versions of a dashboard', () => {
  const history = async () => {
    await choose('Version history');
    return screen.findByRole('dialog', { name: 'Version history' });
  };

  it('are listed with the one of now first, and an old one comes back as a new one', async () => {
    const dialog = await history();
    const rows = await within(dialog).findAllByRole('listitem');
    expect(rows.map((row) => row.querySelector('span')!.textContent)).toEqual([SECRET.dashboardTitle, 'Before', 'At first']);
    expect(within(rows[0]).queryByRole('button')).toBeNull();
    expect(rows[0].textContent).toContain('Current');
    api.open.mockResolvedValue(kept({ version: 4 }));
    await press('Restore version 1');
    expect(api.restore).toHaveBeenCalledWith('d-1', { version: 3, shareRevision: 0, restore: 1 });
    await waitFor(() => expect(api.results.mock.calls.at(-1)![1]).toMatchObject({ version: 4 }));
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(toasts()).toEqual(['Version 1 is back']);
  });

  it.each([
    ['version_changed', 'This dashboard was saved again after you opened it. Load it and choose once more.', true],
    ['version_not_kept', 'This version can no longer be restored.', false],
    ['newer_version', 'This version can no longer be restored.', false],
  ])('refused for %s: says so', async (reason, words, reload) => {
    api.restore.mockRejectedValue(conflict(reason));
    await history();
    await screen.findAllByRole('listitem');
    await press('Restore version 2');
    expect((await screen.findByRole('alert')).textContent).toContain(words);
    expect(screen.queryByRole('button', { name: 'Load it' }) !== null).toBe(reload);
    expect(button('Restore version 1')).toHaveProperty('disabled', reload);
  });

  it('give the keyboard back to the menu they came from', async () => {
    const dialog = await history();
    await within(dialog).findAllByRole('listitem');
    fireEvent.keyDown(dialog, { key: 'Escape' });
    await waitFor(() => expect(document.activeElement).toBe(button('Options for this dashboard')));
  });

  it('says that the page is behind when a newer version is in the list', async () => {
    api.versions.mockResolvedValue({ items: [{ version: 4, title: 'Newer', savedAt: '2026-06-04T10:00:00Z' }, { version: 3, title: 'Mine', savedAt: '2026-06-03T10:00:00Z' }] });
    await history();
    expect((await screen.findByRole('alert')).textContent).toContain('Load it and choose once more.');
    expect(button('Restore version 3')).toHaveProperty('disabled', true);
  });

  it('of one that is gone or not theirs any more are not offered again: the page closes', async () => {
    api.versions.mockRejectedValue(failure(404));
    await openMenu();
    api.open.mockRejectedValue(failure(404));
    await act(async () => { fireEvent.click(screen.getByRole('menuitem', { name: 'Version history' })); });
    await screen.findByText("You can't open this any more.");
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
    expect(document.documentElement.outerHTML).not.toContain(SECRET.dashboardTitle);
  });

  it('that cannot be loaded can be tried again, and a failed restore says so', async () => {
    api.versions.mockRejectedValueOnce(failure(503));
    await history();
    expect((await screen.findByRole('alert')).textContent).toContain('The versions could not be loaded.');
    await press('Try again');
    await screen.findAllByRole('listitem');
    expect(screen.queryByRole('alert')).toBeNull();
    api.restore.mockRejectedValue(failure(500));
    await press('Restore version 2');
    expect((await screen.findByRole('alert')).textContent).toContain('The version could not be restored. Try again.');
    expect(button('Restore version 2')).toHaveProperty('disabled', false);
  });
});

describe('on paper', () => {
  it('times are said in full and each tile says what it counts; the light theme stands in for the dark one', async () => {
    document.documentElement.classList.add('dark');
    try {
      renderPage();
      await screen.findAllByText('4,321');
      expect(screen.getByText(/^Checked now$/)).toBeTruthy();
      expect(screen.queryByText(SECRET.filterValue)).toBeNull();
      act(() => { window.dispatchEvent(new Event('beforeprint')); });
      expect(screen.getByText(/^Checked \d+ \w+ \d{4}, /)).toBeTruthy();
      expect(screen.getAllByText(SECRET.filterValue)).toHaveLength(2);
      expect(document.documentElement.className).toBe('light');
      act(() => { window.dispatchEvent(new Event('afterprint')); });
      expect(document.documentElement.className).toBe('dark');
      expect(screen.queryByText(SECRET.filterValue)).toBeNull();
    } finally {
      document.documentElement.className = '';
    }
  });

  it('somebody else who reads it can print it too', async () => {
    const print = vi.fn();
    vi.stubGlobal('print', print);
    const { id, version, definition: whole, description } = kept();
    api.open.mockResolvedValue({ id, version, definition: { ...whole!, queries: undefined }, description, relation: 'reader', owner: { name: 'Ada', since: null } });
    renderPage();
    await screen.findAllByText('4,321');
    await press('Print');
    await waitFor(() => expect(print).toHaveBeenCalledTimes(1));
    vi.unstubAllGlobals();
  });

  it('the menu prints the page', async () => {
    const print = vi.fn();
    vi.stubGlobal('print', print);
    await choose('Print');
    await waitFor(() => expect(print).toHaveBeenCalledTimes(1));
    vi.unstubAllGlobals();
  });

  describe('the rows a table does not show yet', () => {
    const LIST = [...TILES, tile({ id: 't4', title: 'The list', type: 'table', columns: ['title'], rows: 1, width: 'full' })];
    const page = (at: number) => answer([result('t4', {
      type: 'table', value: 3, total: 3, rows: [{ id: `r${at}`, title: `Row ${at + 1}`, url: '', app: 'Jira', cells: {} }], ...(at < 2 ? { nextPageMark: String(at + 1) } : {}),
    })]);
    const print = vi.fn();
    let later: (at: number) => Promise<ReturnType<typeof answer>>;
    const paper = (when: 'beforeprint' | 'afterprint') => act(() => { window.dispatchEvent(new Event(when)); });
    /** Long enough for a print that should not come. */
    const noPrint = async () => {
      await act(() => new Promise((resolve) => setTimeout(resolve, 200)));
      expect(print).not.toHaveBeenCalled();
    };

    beforeEach(() => {
      print.mockReset();
      vi.stubGlobal('print', print);
      later = async (at) => page(at);
      api.open.mockResolvedValue(kept({}, LIST));
      api.results.mockImplementation(async (_id: string, request: ResultsRequest) => {
        if (request.pageMarks) return later(Number(request.pageMarks[0].mark));
        return answer(request.tiles.map((id) => (id === 't4' ? page(0).tiles![0] : result(id, { value: 4321 }))));
      });
    });
    afterEach(() => vi.unstubAllGlobals());

    it('are read before our own Print, which says how far it is', async () => {
      const second = deferred<ReturnType<typeof answer>>();
      later = (at) => (at === 2 ? second.promise : Promise.resolve(page(at)));
      // Its rows are some of very many: none of them is waited for.
      const first = api.results.getMockImplementation()!;
      api.open.mockResolvedValue(kept({}, [...LIST, { ...LIST[3], id: 't5', title: 'Too long' }]));
      api.results.mockImplementation(async (id: string, request: ResultsRequest) => {
        const got = await first(id, request);
        return request.pageMarks ? got : { ...got, tiles: [...got.tiles.slice(0, -1), { ...page(0).tiles![0], tile: 't5', rows: [], status: 'partial', reason: 'at_least', value: 20_000 }] };
      });
      await choose('Print');
      const dialog = await screen.findByRole('alertdialog', { name: 'Getting the page ready for paper' });
      await within(dialog).findByText('2 of 3 rows');
      await noPrint();
      await act(async () => second.resolve(page(2)));
      await waitFor(() => expect(print).toHaveBeenCalledTimes(1));
      expect(screen.queryByRole('alertdialog')).toBeNull();
      paper('beforeprint');
      for (const row of ['Row 1', 'Row 2', 'Row 3', '3 of 3']) expect(screen.getByText(row)).toBeTruthy();
      expect(screen.getByText(/on this paper/).textContent).toMatch(/^Only 0 of .*20,000/);
    });

    it('are left out when the person does not want to wait, and the paper says so', async () => {
      later = () => new Promise(() => {});
      await choose('Print');
      await press('Print without the rest');
      await waitFor(() => expect(print).toHaveBeenCalledTimes(1));
      expect(screen.queryByRole('alertdialog')).toBeNull();
      expect(screen.getByText('1 of 3')).toBeTruthy();
      paper('beforeprint');
      expect(screen.getByText('Only 1 of 3 rows are on this paper.')).toBeTruthy();
      expect(screen.queryByText('1 of 3')).toBeNull();
      paper('afterprint');
      expect(screen.getByText('1 of 3')).toBeTruthy();
    });

    it('cancelled, nothing is printed and the keyboard is back at the menu', async () => {
      later = () => new Promise(() => {});
      await choose('Print');
      fireEvent.keyDown(await screen.findByRole('alertdialog'), { key: 'Escape' });
      await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
      await noPrint();
      await waitFor(() => expect(document.activeElement).toBe(button('Options for this dashboard')));
    });

    it('that could not be read are missing on paper, without the offer to try again', async () => {
      later = async () => { throw failure(503); };
      await choose('Print');
      await waitFor(() => expect(print).toHaveBeenCalledTimes(1));
      expect(screen.getByText('The next rows could not be read. Try again.')).toBeTruthy();
      paper('beforeprint');
      expect(screen.getByText('Only 1 of 3 rows are on this paper.')).toBeTruthy();
      expect(screen.queryByText('The next rows could not be read. Try again.')).toBeNull();
    });

    it('nothing is printed of a page that ended meanwhile, or was left', async () => {
      later = async () => { throw failure(403); };
      await choose('Print');
      await screen.findByText("You can't open this any more.");
      await noPrint();
      cleanup();

      const slow = deferred<ReturnType<typeof answer>>();
      later = () => slow.promise;
      await choose('Print');
      await screen.findByRole('alertdialog');
      cleanup();
      await act(async () => slow.resolve(page(1)));
      await noPrint();
    });

    it('nor of one that somebody saved meanwhile: its values are gone until the new one is open', async () => {
      later = async () => {
        api.open.mockReturnValue(new Promise(() => {}));
        throw failure(409);
      };
      await choose('Print');
      await waitFor(() => expect(api.open).toHaveBeenCalledTimes(2));
      expect(screen.getByRole('button', { name: 'Options for this dashboard', hidden: true })).toBeTruthy();
      await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull());
      await noPrint();
    });

    it('nor after the page was left while its tiles are still held', async () => {
      const read = deferred<boolean>();
      const { result: hook, unmount } = renderHook(() => usePrint({ readForPaper: () => read.promise } as unknown as Tiles));
      act(() => hook.current.print());
      expect(hook.current.waiting).toBe(true);
      unmount();
      await act(async () => read.resolve(true));
      await noPrint();
    });

    it('nor after the page was left just before the browser was asked', async () => {
      const { result: hook, unmount } = renderHook(() => usePrint({ readForPaper: () => null } as unknown as Tiles));
      act(() => hook.current.print());
      unmount();
      await noPrint();
    });

    it('a second Print just before the browser was asked starts over: one sheet, and not while its tables are read', async () => {
      const read = deferred<boolean>();
      const readForPaper = vi.fn<Tiles['readForPaper']>().mockReturnValueOnce(null).mockReturnValueOnce(read.promise);
      const { result: hook } = renderHook(() => usePrint({ readForPaper } as unknown as Tiles));
      act(() => hook.current.print());
      act(() => hook.current.print());
      expect(hook.current.waiting).toBe(true);
      await noPrint();
      await act(async () => read.resolve(true));
      await waitFor(() => expect(window.print).toHaveBeenCalledTimes(1));
    });

    it('a count that stopped early says that there are more, and is not waited for', async () => {
      api.results.mockImplementation(async (_id: string, request: ResultsRequest) => answer(request.tiles.map((id) => (id === 't4'
        ? { ...page(0).tiles![0], status: 'partial', reason: 'at_least', value: 20_000 }
        : result(id, { value: 4321 })))));
      await choose('Print');
      await waitFor(() => expect(print).toHaveBeenCalledTimes(1));
      expect(api.results.mock.calls.flatMap(([, request]) => (request as ResultsRequest).pageMarks ?? [])).toEqual([]);
      paper('beforeprint');
      expect(screen.getByText(/^Only 1 of .*20,000.* rows are on this paper\.$/)).toBeTruthy();
    });
  });
});
