import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, screen, within } from '@testing-library/react';
import { useToastStore } from '@/lib/store/toast-store';
import { SECRET, answer, dashboard, deferred, failure, result, tile } from './fixtures';
import { go, router } from './navigation';
import { renderPage, switchOn } from './setup-page';

vi.mock('next/navigation', async () => (await import('./navigation')).navigation);

const api = vi.hoisted(() => ({ capabilities: vi.fn(), list: vi.fn(), open: vi.fn(), results: vi.fn(), remove: vi.fn(), report: vi.fn() }));
vi.mock('../api', () => ({ DashboardsApi: api }));

const settle = () => act(async () => { await new Promise((r) => setTimeout(r, 0)); });
const press = async (name: string) => {
  fireEvent.click(screen.getByRole('button', { name }));
  await settle();
};
const dialog = (name = 'Save as report') => screen.getByRole('alertdialog', { name });

async function openMenu(): Promise<void> {
  const trigger = screen.getByRole('button', { name: 'Options for this dashboard' });
  act(() => trigger.focus());
  fireEvent.keyDown(trigger, { key: 'Enter' });
  await settle();
}

async function openDialog(): Promise<void> {
  renderPage();
  await settle();
  await openMenu();
  fireEvent.click(screen.getByRole('menuitem', { name: 'Save as report' }));
  await settle();
}

beforeEach(() => {
  switchOn();
  go('dashboardId=d-1');
  vi.spyOn(console, 'error').mockImplementation(() => {});
  api.capabilities.mockResolvedValue({ available: true, reasons: [] });
  api.open.mockResolvedValue(dashboard([tile({ id: 't1', title: SECRET.tileTitle }), tile({ id: 't2', title: 'The rest' })]));
  api.results.mockResolvedValue(answer([result('t1'), result('t2')]));
  api.report.mockResolvedValue({ id: 'a-1', onlyForMaker: [] });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  Object.values(api).forEach((mock) => mock.mockReset());
  router.push.mockReset();
  useToastStore.setState({ toasts: [] });
});

describe('Save as report', () => {
  it('says what is kept before it keeps anything, and sends the version that is open', async () => {
    await openDialog();
    expect(dialog().textContent).toContain('Keeps the numbers as you can see them now, with the time.');
    expect(dialog().textContent).toContain('If a record behind it is deleted, this report is removed.');
    expect(api.report).not.toHaveBeenCalled();

    await press('Save report');
    expect(api.report.mock.calls).toEqual([['d-1', 3, Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC']]);
    expect(dialog('Report saved').textContent).toContain('Only you can open it until you share it.');

    await press('Open report');
    expect(router.push).toHaveBeenCalledWith('/artifacts/report/?artifactId=a-1');
  });

  it('says why nobody else can open it, as soon as that is known', async () => {
    api.report.mockResolvedValue({
      id: 'a-1',
      onlyForMaker: [
        { tile: 't1', reason: 'zero' }, { tile: 't2', reason: 'at_least' }, { tile: 't2', reason: 'unfinished' },
        { tile: 't1', reason: 'parents_not_named' }, { tile: null, reason: 'no_records' }, { tile: null, reason: 'too_many_records' }, { tile: null, reason: 'made_up' },
      ],
    });
    await openDialog();
    await press('Save report');
    expect(dialog('Report saved').textContent).toContain('Only you can open this report:');
    expect(within(dialog('Report saved')).getAllByRole('listitem').map((l) => l.textContent)).toEqual([
      `“${SECRET.tileTitle}” found nothing, which can't be checked for somebody else.`,
      '“The rest” was not counted completely.',
      `“${SECRET.tileTitle}” asks about parent records without naming them.`,
      'It counts no records.',
      'It was made from too many records.',
      "It can't be checked for somebody else.",
    ]);
  });

  it('pressed twice makes one, and is not closed while it is made', async () => {
    const making = deferred<{ id: string; onlyForMaker: [] }>();
    api.report.mockReturnValue(making.promise);
    await openDialog();
    const button = screen.getByRole('button', { name: 'Save report' });
    fireEvent.click(button);
    fireEvent.click(button);
    await settle();
    fireEvent.keyDown(dialog(), { key: 'Escape' });
    await settle();
    expect(dialog()).toBeTruthy();
    making.resolve({ id: 'a-1', onlyForMaker: [] });
    await settle();
    expect(dialog('Report saved')).toBeTruthy();
    expect(api.report).toHaveBeenCalledTimes(1);
  });

  it.each([
    [failure(409, { reasonCode: 'too_many_records' }), 'This dashboard counts more records than a report can hold. Narrow a filter.'],
    [failure(409, { reasonCode: 'records_changed' }), 'Records changed while the report was made. Try again.'],
    [failure(409, { reasonCode: 'version_changed' }), 'This dashboard has changed since you opened it. Open it again.'],
    [failure(409, { reasonCode: 'newer_version' }), 'This dashboard needs a newer version of PipesHub.'],
    [failure(429), 'Too many requests. Wait a moment and try again.'],
    [failure(404), "You can't open this any more."],
    [failure(503, { reasonCode: 'unavailable' }), 'The report could not be saved. Try again.'],
    // Nobody knows whether it was made: a second one is not to be made without a look.
    [failure(504), 'No answer came, so the report may have been saved. Look in All artifacts before you try again.'],
    [failure(undefined), 'No answer came, so the report may have been saved. Look in All artifacts before you try again.'],
  ])('says in our words why there is none, never in the server\'s (%#)', async (error, words) => {
    api.report.mockRejectedValue({ ...error, message: SECRET.filterValue });
    await openDialog();
    await press('Save report');
    expect(screen.getByRole('alert').textContent).toContain(words);
    expect(document.body.textContent).not.toContain(SECRET.filterValue);
    expect(useToastStore.getState().toasts).toEqual([]);
    expect(screen.getByRole('button', { name: 'Save report' })).toBeTruthy();
  });

  it('is offered to somebody it is shared with', async () => {
    const { id, version, definition, description } = dashboard([tile({ id: 't1', query: undefined })]);
    api.open.mockResolvedValue({ id, version, definition: { ...definition!, queries: undefined }, description, relation: 'reader', owner: { name: 'Ada', since: null } });
    renderPage();
    await settle();
    await openMenu();
    fireEvent.click(screen.getByRole('menuitem', { name: 'Save as report' }));
    await settle();
    await press('Save report');
    expect(api.report.mock.calls).toEqual([['d-1', 3, Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC']]);
    expect(dialog('Report saved')).toBeTruthy();
  });

  it('is not offered while nothing can be counted', async () => {
    api.open.mockResolvedValue(dashboard([tile({ id: 't1' })], { description: null, descriptionReason: 'unavailable' }));
    renderPage();
    await settle();
    await openMenu();
    expect(screen.getByRole('menuitem', { name: 'Delete' })).toBeTruthy();
    expect(screen.queryByRole('menuitem', { name: 'Save as report' })).toBeNull();
  });
});
